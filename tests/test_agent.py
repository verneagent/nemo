"""Tests for nemo.agent main loop behavior."""

import asyncio
import json
import os
import shlex
import sys
import urllib.error
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest import mock

import pytest

import nemo.agent
from nemo.coding_agent import CodingAgent, SteerReceipt
from nemo.agent import (
  _IDLE_PROMPT_PREFIX,
  _RECALL_PROMPT_PREFIX,
  _SESSION_PICKER_LIMIT,
  _deliver_idle_card,
  _idle_budget_card,
  _idle_notifier_for,
  _session_picker_options,
  _format_turn_error_message,
  _format_rate_limit_notice,
  _display_model,
  _in_turn_filtered_out,
  _interrupt_and_drain,
  _is_user_message_event,
  _merge_group,
  _merge_pending,
  _requeue_pending,
  _restart_model_arg,
  _send_response,
  _should_send_plain_text,
  _build_working_card,
  _update_done_card_with_fallback,
  IdleTurnBudget,
  MonitorCard,
  MonitorCards,
  MAX_IDLE_AUTO_TURNS,
  main_loop,
)
from nemo import cards
from nemo.channel import CardRef, Channel, IncomingMessage
from nemo.lark_channel import LarkChannel
from nemo.turn import (
  AnswerDeltaEvent, AnswerEvent, BackgroundTaskDoneEvent,
  BackgroundTurnDoneEvent,
  CompactNoticeEvent, CompactStartedEvent, DoneEvent,
  ProgressEvent, RateLimitNoticeEvent, TaskDoneEvent, TaskStartedEvent, VoiceTextReplyEvent,
  VoiceMediaStartedEvent, VoiceTranscriptEvent,
)


class _FakeDB:
  def __init__(self, _project_dir):
    self._session_id = "sess_1"

  def get_model_effort(self, *_args):
    return ""

  def set_model_effort(self, *_args):
    pass

  def get_chat_owner(self, _chat_id):
    return None

  def activate(self, session_id, *_args, **_kwargs):
    self._session_id = session_id

  def deactivate(self, _session_id):
    pass

  def close(self):
    pass

  def record_received(self, **_kwargs):
    pass

  def record_sent(self, *_args, **_kwargs):
    pass

  def clear_working(self, _session_id):
    pass

  def set_working(self, _session_id, _message_id, card_id=None):
    pass

  def get_session(self, _session_id):
    return {}

  def get_sdk_session_id(self, _chat_id, _agent, _endpoint_key=""):
    return ""

  def set_sdk_session_id(self, _chat_id, _sdk_session_id, _agent, _endpoint_key=""):
    pass

  def record_monitor(self, _chat_id, _task_id, _description=""):
    pass

  def clear_monitor(self, _task_id):
    pass

  def clear_monitors(self, _chat_id):
    pass

  def take_stale_monitors(self, _chat_id):
    return []


class _FakeChannel:
  reply_format_hint = ""
  meeting_policy = Channel.meeting_policy
  deliver_reply_artifacts = Channel.deliver_reply_artifacts
  meeting_request = Channel.meeting_request
  meeting_voice = Channel.meeting_voice
  update_meeting_transcript = Channel.update_meeting_transcript
  send_voice_text_reply = Channel.send_voice_text_reply

  def __init__(self, _chat_id):
    self.token = "tok"
    self._count = 0
    self._permission_active = False
    # Every card sent to the chat, in order — the only way to inspect a card
    # whose CONTENT is the assertion (a `/forks` listing's links and buttons).
    self.cards = []

  async def start(self):
    pass

  async def stop(self):
    pass

  async def resolve_operator_and_bot(self, _email):
    return "ou_user", "ou_bot"

  async def ensure_workspace_claimed(self, _project_dir, _model):
    pass

  async def get_chat_info(self, _chat_id):
    return {"owner_id": "ou_bot"}

  async def get_chat_members(self, _chat_id):
    return []

  async def send_card(self, _chat_id, _card):
    self.cards.append(_card)
    return "om_reply"

  # The Channel ABC's default implementation delegates to update_card; this
  # fake isn't a Channel subclass, so it has to spell it out or the working
  # card's progress refreshes are silently skipped.
  async def update_progress_card(self, card_id, card):
    return await self.update_card(card_id, card)

  # The turn-card transport contract (Channel defaults): this fake is not a
  # Channel subclass, so it spells out the defaults too.
  async def send_turn_card(self, chat_id, card):
    return CardRef(message_id=await self.send_card(chat_id, card))

  async def update_turn_card(self, ref, card, *, force=False):
    if force:
      return CardRef(message_id=await self.update_card(ref.message_id, card))
    return CardRef(
      message_id=await self.update_progress_card(ref.message_id, card))

  async def send_text_in_thread(self, anchor_message_id, text):
    # A /fork's last-resort delivery (Channel default). The main loop never
    # opens a branch; present so the conformance test below stays honest.
    del anchor_message_id
    return await self.send_text(self.chat_id, text)

  # Threaded twin of send_turn_card (Channel default): the main loop never
  # opens a branch, but the conformance test below requires every default.
  async def send_turn_card_in_thread(self, anchor_message_id, card):
    message_id, _thread_id = await self.send_card_in_thread(
      anchor_message_id, card)
    return CardRef(message_id=message_id), _thread_id

  # Stage B contract (Channel defaults): a legacy fake has nothing to
  # animate and no stream to close. Spelled out because this fake is not a
  # Channel subclass — without them the Done path raises AttributeError and
  # the test hangs waiting for a card that never lands.
  async def stream_turn_answer(self, ref, _text, *, elapsed=0):
    return ref

  async def stop_turn_answer_stream(self, _ref):
    return None

  # Stage C contract (Channel default): a legacy fake renders the answer
  # once, when it is final. Without this the AnswerEvent branch raises
  # AttributeError and the turn dies before the Done card.
  async def live_turn_answer(self, _ref, _text, *, elapsed=0):
    return None

  # The elapsed clock is always armed now; this fake has no answer element,
  # so a tick ends it. Spelled out because this fake is not a Channel
  # subclass and the conformance test below insists on it.
  async def tick_entity_clock(self, _ref, _content, *, preview=None, answer_summary=""):
    return False

  # The remaining Channel defaults the agent loop may reach. Present so the
  # conformance test below stays honest; none of them are exercised here.
  def supports_threads(self):
    return False

  async def send_card_in_thread(self, *_args, **_kwargs):
    return "om_thread"

  async def update_workspace_tag(self, _project_dir):
    return None

  async def send_text(self, _chat_id, _text):
    return "om_text"

  async def update_status(self, _model, _state, _agent="", effort=None):
    pass

  async def set_codex_upgrade_badge(self, _badge):
    pass

  async def receive(self, timeout=300):
    del timeout
    if self._count == 0:
      self._count += 1
      from nemo.channel import IncomingMessage
      return IncomingMessage(
        event_type="im.message.receive_v1",
        chat_id="oc_test",
        sender_id="ou_user",
        message_id="om_src",
        msg_type="text",
        text="hi",
        create_time="1",
      )
    if self._count == 1:
      self._count += 1
      from nemo.channel import IncomingMessage
      return IncomingMessage(
        event_type="im.message.receive_v1",
        chat_id="oc_test",
        sender_id="ou_user",
        message_id="om_exit",
        msg_type="text",
        text="/exit",
        create_time="2",
      )
    return None

  def push_back(self, _message):
    pass

  async def add_reaction(self, _message_id, _emoji_type):
    return "r_thinking"

  async def remove_reaction(self, _message_id, _reaction_id):
    pass

  async def release_workspace(self):
    pass

  @property
  def permission_active(self):
    return self._permission_active

  @permission_active.setter
  def permission_active(self, active):
    self._permission_active = active


class _QueuedChannel(_FakeChannel):
  def __init__(self, _chat_id, messages):
    super().__init__(_chat_id)
    self._messages = list(messages)

  async def receive(self, timeout=300):
    del timeout
    if self._messages:
      return self._messages.pop(0)
    return None


def _missing_channel_defaults(cls: type) -> list[str]:
  """Every non-abstract Channel member this duck-typed fake does not have.

  A real Channel subclass inherits each new default for free; a fake that
  merely mimics the surface does not. Stage C added
  ``Channel.live_turn_answer`` and ``_FakeChannel`` lacked it, so the
  AnswerEvent branch raised AttributeError mid-turn and the Done card never
  landed — every main-loop test using the fake failed as if it hung.
  """
  missing = []
  for name, value in vars(Channel).items():
    if name.startswith("_") or name in ("turn_ctx",):
      continue
    if name in Channel.__abstractmethods__:
      continue
    if isinstance(value, property) or callable(value):
      if not hasattr(cls, name):
        missing.append(name)
  return missing


def test_the_agent_channel_double_covers_every_channel_default():
  assert _missing_channel_defaults(_FakeChannel) == []


def test_control_the_channel_double_check_catches_a_missing_default(
    monkeypatch):
  monkeypatch.delattr(_FakeChannel, "live_turn_answer")
  assert "live_turn_answer" in _missing_channel_defaults(_FakeChannel)


class _FakeAgent(CodingAgent):
  def __init__(self, *_args, **_kwargs):
    pass

  async def start(self, _project_dir, _model, resume=""):
    del resume
    pass

  async def reset(self, _project_dir, _model, resume=""):
    del resume
    pass

  def resolve_model(self, _project_dir, model):
    return model

  def effort_endpoint(self):
    return ""

  def effort_options(self, _project_dir, _model):
    from nemo.coding_agent import EffortOptions
    return EffortOptions(("low", "medium", "high"))

  def set_effort(self, _effort):
    pass

  def set_idle_notifier(self, _handler):
    pass

  def set_watch_armer(self, armer, host_loop):
    # The host installs this at boot and again after an /agent switch; a
    # fake that lacked it made every main_loop test raise AttributeError.
    self.watch_armer = armer
    self.watch_host_loop = host_loop

  async def interrupt(self):
    pass

  async def stop(self):
    pass

  def trailing_note(self, _session_id):
    return ""

  async def run_turn(self, _prompt, on_event):
    def _emit():
      on_event(AnswerEvent("hi! how can i help?"))
      on_event(DoneEvent(cost=0.01, usage={"input_tokens": 1}))

    await asyncio.to_thread(_emit)
    return 0.01, {"input_tokens": 1}


class _RecordingChannel(_FakeChannel):
  def __init__(self, _chat_id):
    super().__init__(_chat_id)
    self.sent_cards = []
    self.sent_texts = []

  async def send_card(self, chat_id, card):
    self.sent_cards.append((chat_id, card))
    return "om_card"

  async def send_text(self, chat_id, text):
    self.sent_texts.append((chat_id, text))
    return "om_text"


def test_text_only_turn_clears_thinking_reaction(tmp_path):
  remove_reaction = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", _FakeChannel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch.object(_FakeChannel, "add_reaction", return_value="r_thinking") as add_reaction, \
       mock.patch.object(_FakeChannel, "remove_reaction", remove_reaction), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  add_reaction.assert_awaited_once_with("om_src", "THINKING")
  remove_reaction.assert_awaited_once_with("om_src", "r_thinking")


def test_turn_error_message_adds_compact_recovery_hint():
  msg = (
    "Error running remote compact task: stream disconnected before completion: "
    "error sending request for url "
    "(https://chatgpt.com/backend-api/codex/responses/compact)"
  )

  out = _format_turn_error_message(msg)

  assert "Session compaction failed" in out
  assert "`/clear`" in out
  assert "`/session recall`" in out
  assert "Original error" in out


def test_turn_error_message_adds_prefill_memory_guard_recovery_hint():
  msg = (
    "API Error: 400 oMLX prefill memory guard rejected this prompt: "
    "Prefill would require ~70.85 GB peak (current 67.75 GB + KV+SDPA "
    "3.10 GB) but the prefill limit is 69.17 GB"
  )

  out = _format_turn_error_message(msg)

  assert "prefill KV memory" in out
  assert "attempted one compaction and retry" in out
  assert "`/compact`" in out
  assert "`/clear`" in out
  assert "Original error" in out


def test_turn_error_message_does_not_duplicate_existing_recovery_hint():
  msg = (
    "Codex session compaction failed.\n\n"
    "Recommended recovery: run `/clear`, then `/session recall`.\n\n"
    "Original error: responses/compact"
  )

  assert _format_turn_error_message(msg) == msg


def test_turn_error_message_adds_codex_backend_recovery_hint():
  msg = (
    "stream disconnected before completion: error sending request for url "
    "(https://chatgpt.com/backend-api/codex/responses)"
  )

  out = _format_turn_error_message(msg)

  assert "Codex could not connect to the ChatGPT Codex backend" in out
  assert "`/agent claude`" in out
  assert "`/model deepseek-v4-pro`" in out
  assert "Original error" in out


def test_turn_error_message_adds_empty_response_recovery_hint():
  """An empty-response turn error (the CLI's "No response requested."
  placeholder) surfaces operator guidance instead of a bare/technical message
  or a misleading empty Done card."""
  msg = "Model returned an empty response (no text, thinking, or tool use)"

  out = _format_turn_error_message(msg)

  assert "empty response" in out
  assert "send your message again to retry" in out
  assert "/model" in out
  assert "Original error" in out


def test_turn_error_message_adds_incomplete_turn_recovery_hint():
  """An incomplete-turn error (the model started working — exploring, editing,
  reasoning — but its response ended before a final answer) must surface
  recovery guidance: resend to continue the job, or switch models."""
  msg = (
    "Incomplete turn: the model's response ended before a final text answer "
    "(only thinking/tool output)"
  )

  out = _format_turn_error_message(msg)

  assert "stopped midway" in out
  assert "send your message again" in out
  assert "/model" in out
  assert "Original error" in out


def test_idle_esc_is_silent(tmp_path):
  from nemo.channel import IncomingMessage

  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_esc",
      msg_type="text",
      text="/esc",
      create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_exit",
      msg_type="text",
      text="/exit",
      create_time="2",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  send_response.assert_not_awaited()


def test_restart_command_spawns_lifecycle_helper_and_exits(tmp_path):
  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_restart",
      msg_type="text",
      text="/restart",
      create_time="1",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.lifecycle.spawn_lifecycle_helper", return_value="/tmp/life.log") as spawn, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop(
      "oc_test", str(tmp_path), "claude-opus-4-6",
      agent="claude", permission_mode="acceptEdits", effort="high",
    ))

  assert result == 0
  spawn.assert_called_once()
  spec = spawn.call_args.args[0]
  assert spec.chat_id == "oc_test"
  assert spec.project_dir == str(tmp_path)
  assert spec.agent == "claude"
  assert spec.model == "claude-opus-4-6"
  assert spec.permission_mode == "acceptEdits"
  assert spec.effort == "high"
  assert "Restarting Nemo" in send_response.await_args.args[2]


def test_upgrade_editable_does_not_restart(tmp_path):
  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_upgrade",
      msg_type="text",
      text="/upgrade",
      create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_exit",
      msg_type="text",
      text="/exit",
      create_time="2",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.lifecycle.is_editable_install", return_value=True), \
       mock.patch("nemo.lifecycle.spawn_lifecycle_helper") as spawn, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  spawn.assert_not_called()
  assert "editable" in send_response.await_args_list[0].args[2]


def test_runtime_commands_report_codex_app_server_compatibility(tmp_path):
  from nemo.codex_upgrade import CodexHealth
  from nemo.lifecycle import UpgradeCheckResult

  channel = _QueuedChannel("oc_test", [
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id=f"om_{index}",
                    msg_type="text", text=text, create_time=str(index))
    for index, text in enumerate(("/version", "/upgrade check", "/exit"), start=1)
  ])
  send_response = mock.AsyncMock()
  health = CodexHealth("incompatible", "codex-cli 0.179.0", "turn/steer")
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.codex_upgrade.probe", return_value=health), \
       mock.patch("nemo.commands.format_version_report", return_value="Runtime versions"), \
       mock.patch("nemo.lifecycle.check_pypi_upgrade", return_value=UpgradeCheckResult(
         0, "1.0", "1.0", False, "Nemo is up to date")), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6")) == 0

  version_report, upgrade_report = [call.args[2] for call in send_response.await_args_list]
  assert "Runtime versions" in version_report and "turn/steer" in version_report
  assert "Nemo is up to date" in upgrade_report and "turn/steer" in upgrade_report


class _ForkManagerStub:
  """ForkManager stand-in that reports its branches ONCE.

  One shot so a guarded command can be followed by a terminator (`/exit`)
  that really ends the loop: the guard must leave the daemon running, and a
  fake channel that only ever returns None would wait forever.
  """

  def __init__(self, branches, infos=None):
    self._branches = list(branches)
    self._infos = list(infos or [])
    self._reported = False

  def get(self, _thread_id):
    return None

  def dormant_branch(self, _thread_id):
    return None

  async def notice_dormant(self, _info):
    pass

  def listing(self):
    """What `/forks` reads — see ForkManager.listing (live AND closing)."""
    return list(self._infos)

  def branch_labels(self):
    if self._branches and not self._reported:
      self._reported = True
      return list(self._branches)
    return []

  async def shutdown(self):
    pass


class _RecordingForkManager:
  """ForkManager stand-in that records every `open` call's kwargs.

  The `/fork` command reaches the manager as a token (`__fork_safe__:…`)
  that the main loop DECODES into ``writable`` / ``fresh`` / ``isolated``;
  a transposed argument at either dispatch site would silently open the
  wrong kind of branch, so both sites are driven here.
  """

  def __init__(self, *_a, **_k):
    self.opened = []
    self.routed = []

  def get(self, _thread_id):
    return None  # no live fork → thread routing is a no-op here

  def dormant_branch(self, _thread_id):
    return None

  async def notice_dormant(self, _info):
    pass

  def count(self):
    return 0

  def branch_labels(self):
    return []

  async def open(self, **kwargs):
    self.opened.append(kwargs)

  def route(self, thread_id, prompt, message_id="", *, prompt_summary=None):
    self.routed.append((thread_id, prompt))
    return False

  async def close(self, _thread_id):
    return False

  async def shutdown(self):
    pass


def _run_with_forks(channel, branches, project_dir, infos=None):
  """Drive one main_loop with `branches` live forks; returns (result, send)."""
  send_response = mock.AsyncMock()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch(
         "nemo.agent.ForkManager",
         return_value=_ForkManagerStub(branches, infos)), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(
      main_loop("oc_test", str(project_dir), "claude-opus-4-6"))
  return result, send_response


def _command_message(command, mid="om_cmd"):
  return IncomingMessage(
    event_type="im.message.receive_v1",
    chat_id="oc_test",
    sender_id="ou_user",
    message_id=mid,
    msg_type="text",
    text=command,
    create_time="1",
  )


def _run_native_meeting_turn(tmp_path, group_config, *, skip_meeting_prompt=False):
  from nemo.lark.meetings import MEETING_POLICY, MeetingMessages

  native = IncomingMessage(
    event_type="im.message.receive_v1", chat_id="oc_test", sender_id="ou_user",
    message_id="om_native", msg_type="video_chat", text="[video_chat message]",
  )
  end = _command_message("@_user_1 /exit", "om_exit")
  end.mentions = [{"key": "@_user_1", "id": "ou_bot"}]
  channel = _QueuedChannel("oc_test", [native, end])
  channel.meeting_policy = MEETING_POLICY
  channel.meeting_request = MeetingMessages(
    mock.Mock(return_value={
      "msg_type": "video_chat", "chat_id": "oc_test", "message_id": "om_native",
      "sender": {"sender_type": "user", "id_type": "open_id", "id": "ou_user"},
      "body": {"content": '{"meet_number":"870636296","end_time":null}'},
    }),
  ).request
  if skip_meeting_prompt:
    channel.meeting_request = mock.Mock(return_value=None)
  runner = _FakeAgent()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=runner) as build_agent, \
       mock.patch.object(runner, "run_turn", wraps=runner.run_turn) as run_turn, \
       mock.patch("nemo.agent._send_response", new_callable=mock.AsyncMock), \
       mock.patch("nemo.group_config.load_config", return_value=group_config), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6")) == 0

  return run_turn, build_agent.call_args.kwargs["system_prompt"]


@pytest.mark.parametrize("group_config", [
  {"need_mention": True},
  {"need_mention": True, "meeting_auto_join": False},
])
def test_native_meeting_card_reaches_the_model_without_meeting_config(tmp_path, group_config):
  run_turn, policy = _run_native_meeting_turn(tmp_path, group_config)
  run_turn.assert_awaited_once()
  prompt = run_turn.await_args.args[0]
  assert "verified, active Lark Video Chat card" in prompt
  assert "870636296" in prompt
  assert "Browser voice is unavailable" in prompt
  assert "```sh" not in prompt
  assert "normally invites you to join" in policy


def test_control_without_meeting_prompt_native_card_is_filtered_by_mentions(tmp_path):
  run_turn, _ = _run_native_meeting_turn(
    tmp_path, {"need_mention": True}, skip_meeting_prompt=True,
  )
  run_turn.assert_not_called()


def test_meeting_requests_queued_during_a_turn_keep_their_own_messages():
  first = _command_message("first", "om_first")
  native = replace(first, message_id="om_native", msg_type="video_chat",
                   text="[video_chat message]")
  explicit = _command_message("请加入会议 870636296", "om_explicit")
  last = _command_message("last", "om_last")
  merged, separate = _merge_pending(
    [first, native, explicit, last], separate={native.message_id, explicit.message_id},
  )
  assert merged.text.endswith("first\nlast")
  assert separate == [native, explicit]


@pytest.mark.parametrize("sender, selects_voice, disconnects, expected_calls, need_mention, switch_mention", [
  ("ou_user", True, False, 1, False, ""), ("ou_user", True, True, 1, False, ""),
  ("ou_user", False, False, 0, False, ""), ("ou_guest", True, False, 0, False, ""),
  ("ou_user", True, False, 1, True, ""), ("ou_user", True, False, 1, False, "invite"),
  ("ou_user", True, False, 1, False, "on"), ("ou_user", True, False, 1, True, "off"),
  ("ou_user", True, False, 1, True, "off_bare"),
  ("ou_user", True, False, 1, False, "unavailable"), ("ou_user", True, False, 1, False, "save_error"),
  ("ou_user", True, False, 1, False, "live"),
])
def test_natural_invitation_only_connects_voice_when_the_operator_model_selects_it(
    tmp_path, sender, selects_voice, disconnects, expected_calls, need_mention, switch_mention,
):
  notices = _exercise_operator_meeting_invitation(
    tmp_path, sender, selects_voice, disconnects, expected_calls, need_mention, switch_mention,
  )
  if disconnects:
    assert notices == ["已加入飞书会议，语音连接随后中断。\n\nmedia disconnected"]


def test_control_without_the_media_started_event_reports_a_connection_setup_failure(tmp_path, monkeypatch):
  monkeypatch.setattr(nemo.agent, "VoiceMediaStartedEvent", type("OtherVoiceEvent", (), {}))
  notices = _exercise_operator_meeting_invitation(tmp_path, "ou_user", True, True, 1, False, "")
  assert notices == ["已加入飞书会议，Codex 语音接通失败。\n\nmedia disconnected"]


def _exercise_meeting_controls_and_publication(tmp_path, *, immediate=None, failures=None):
  stop = asyncio.Event()
  finish_started = asyncio.Event()
  release_recording = asyncio.Event()
  next_turn = asyncio.Event()
  resumed_transcript = asyncio.Event()
  model_actions = []
  renders = asyncio.Queue()
  transcribed = []
  resumed_snapshots = []
  live_deliveries = []
  accepted_old_leave = []

  class MeetingChannel(_QueuedChannel):
    def meeting_request(self, message, *_args, **_kwargs):
      from nemo.channel import MeetingContext

      if message.message_id != "om_cmd":
        return None

      async def prepare():
        return MeetingContext("Join the meeting", "https://vc-sg.larksuite.com/j/870636296")
      return prepare

    @asynccontextmanager
    async def meeting_voice(self, *_args, **_kwargs):
      record_text = None

      complete_recording = None

      async def set_recording(enabled, on_text=None, *, on_complete=None, on_failure=None):
        nonlocal record_text, complete_recording
        model_actions.append(enabled)
        if enabled:
          record_text = on_text
          complete_recording = on_complete
          if failures is not None:
            on_failure()
            on_failure()

      async def finish_recording():
        finish_started.set()
        await release_recording.wait()
        record_text("静音期间只转写")
        complete_recording()
        return failures is not None

      yield mock.Mock(instruction="Join", bridge=mock.Mock(),
                      set_recording_only=set_recording, finish_recording=finish_recording)

    async def receive(self, timeout=300):
      while not self._messages:
        await asyncio.sleep(0.01)
      return await super().receive(timeout)

    async def send_turn_card(self, _chat_id, card):
      renders.put_nowait(dict(_card_buttons(card)))
      return CardRef("om_working")

    async def update_turn_card(self, ref, card, *, force=False):
      renders.put_nowait(dict(_card_buttons(card)))
      return ref

    async def update_meeting_transcript(self, source, _url, _start, segments, drafts, *, delivery, final, incomplete):
      if final:
        assert source.message_id == "om_cmd"
        assert delivery is live_deliveries[-1]
        transcribed.extend(event.text for event in segments)
      else:
        live_deliveries.append(delivery)
        confirmed, preview = ([event.text for event in events] for events in (segments, drafts))
        if "解除静音后的发言" in confirmed + preview:
          resumed_snapshots.append((confirmed, preview))
          resumed_transcript.set()

  channel = MeetingChannel("oc_test", [_command_message("进来聊两句")])

  def click(action, sender="ou_user"):
    channel._messages.append(IncomingMessage(
      event_type="card.action.trigger", chat_id="oc_test", message_id="om_working",
      operator_id=sender, action_value={"action": action},
    ))

  async def next_buttons(label):
    while True:
      buttons = await renders.get()
      if label in buttons:
        return buttons

  class Agent(_FakeAgent):
    def supports_voice(self):
      return True

    async def run_turn(self, prompt, emit):
      if "下一个问题" in prompt:
        next_turn.set()
        channel._messages.append(_command_message("/exit", "om_exit"))
        return 0.0, {}
      await asyncio.to_thread(emit, ProgressEvent("tool", "join", first=True))
      return 0.0, {}

    async def run_voice(self, _bridge, emit):
      assert await next_buttons("Stop") == {"Stop": "__stop__"}
      emit(VoiceMediaStartedEvent())
      try:
        buttons = await asyncio.wait_for(next_buttons("Mute"), timeout=0.5)
        if immediate is not None:
          immediate.append(True)
      except TimeoutError:
        if immediate is not None:
          immediate.append(False)
        await asyncio.to_thread(emit, ProgressEvent("thinking", "audio connected", first=True))
        buttons = await next_buttons("Mute")
      assert set(buttons) == {"Leave", "Mute"}
      old_leave = buttons["Leave"]
      click(buttons["Mute"], "ou_stranger")
      click("meeting_voice:expired:leave")
      click(buttons["Mute"])
      click(buttons["Mute"])  # duplicate click from the old render
      buttons = await next_buttons("Unmute")
      assert model_actions == [True]
      if failures is not None:
        failures.append("still muted")
      emit(VoiceTranscriptEvent("assistant", "旧回复的尾音"))
      click(buttons["Unmute"])
      buttons = await next_buttons("Mute")
      assert model_actions == [True, False]
      emit(VoiceTranscriptEvent("user", "解除静音后的发言"))
      await asyncio.wait_for(resumed_transcript.wait(), timeout=2)
      click(old_leave)
      try:
        await asyncio.wait_for(stop.wait(), timeout=0.3)
      except TimeoutError:
        accepted_old_leave.append(False)
        click(buttons["Leave"])
        await stop.wait()
      else:
        accepted_old_leave.append(True)
      channel._messages.append(_command_message("下一个问题", "om_next"))
      return 0.0, {}

    async def interrupt(self):
      model_actions.append("leave")
      stop.set()

  with mock.patch("nemo.agent.load_credentials", return_value={
      "app_id": "id", "app_secret": "secret", "email": "user@example.com"}), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=Agent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    async def run():
      task = asyncio.create_task(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))
      try:
        await asyncio.wait_for(finish_started.wait(), timeout=4)
        try:
          await asyncio.wait_for(next_turn.wait(), timeout=1)
        except TimeoutError:
          return False
        return True
      finally:
        release_recording.set()
        assert await asyncio.wait_for(task, timeout=5) == 0

    started_before_transcription = asyncio.run(run())
  assert model_actions == [True, False, "leave"]
  return accepted_old_leave, started_before_transcription, transcribed, resumed_snapshots


def _dictation_notice_timeline(tmp_path, monkeypatch):
  events = []

  async def send(channel, chat_id, text, db):
    if "未能转写" in text:
      events.append("notice")
    return "om_notice"

  monkeypatch.setattr(nemo.agent, "_send_response", send)
  _exercise_meeting_controls_and_publication(tmp_path, failures=events)
  return events


def test_dictation_failure_notifies_once_while_muted(tmp_path, monkeypatch):
  assert _dictation_notice_timeline(tmp_path, monkeypatch) == ["notice", "still muted"]


def test_control_without_live_dictation_notice_only_warns_at_leave(tmp_path, monkeypatch):
  monkeypatch.setattr(nemo.agent._DictationNotice, "notify", lambda self: None)
  assert _dictation_notice_timeline(tmp_path, monkeypatch) == ["still muted", "notice"]


def test_media_start_switches_stop_to_leave_and_mute_without_progress(tmp_path):
  immediate = []
  _exercise_meeting_controls_and_publication(tmp_path, immediate=immediate)
  assert immediate == [True]


def test_control_without_start_refresh_buttons_wait_for_progress(tmp_path, monkeypatch):
  async def skip_refresh(redraw):
    pass

  monkeypatch.setattr(nemo.agent, "_refresh_meeting_controls", skip_refresh)
  immediate = []
  _exercise_meeting_controls_and_publication(tmp_path, immediate=immediate)
  assert immediate == [False]


def test_meeting_working_card_leaves_with_the_original_button_and_publishes_in_order(tmp_path):
  assert _exercise_meeting_controls_and_publication(tmp_path) == (
    [True], True, ["静音期间只转写", "解除静音后的发言"], [([], ["解除静音后的发言"])],
  )


def test_control_rotating_the_session_token_invalidates_the_original_leave_button(tmp_path, monkeypatch):
  def rotate(instance, **changes):
    if isinstance(instance, cards.MeetingControls):
      changes["token"] = instance.token + "-rotated"
    return replace(instance, **changes)

  monkeypatch.setattr(nemo.agent.dataclasses, "replace", rotate)
  old_leave, _, _, _ = _exercise_meeting_controls_and_publication(tmp_path)
  assert old_leave == [False]


def test_control_awaiting_dictation_holds_the_next_chat_turn(tmp_path, monkeypatch):
  async def wait_for_dictation(ready, publication, *, recording):
    await ready
    await publication

  monkeypatch.setattr(nemo.agent, "_settle_meeting_publication", wait_for_dictation)
  _, started_before_transcription, _, _ = _exercise_meeting_controls_and_publication(tmp_path)
  assert not started_before_transcription


def test_control_appending_dictation_results_on_completion_reorders_the_transcript(tmp_path, monkeypatch):
  original = nemo.agent._meeting_transcript_segments
  monkeypatch.setattr(nemo.agent, "_meeting_transcript_segments",
                      lambda history: original(sorted(history, key=lambda slot: isinstance(slot, nemo.agent._MeetingRecording))))
  _, _, transcript, _ = _exercise_meeting_controls_and_publication(tmp_path)
  assert transcript == ["解除静音后的发言", "静音期间只转写"]


def test_control_sealing_after_an_open_recording_exposes_a_reorderable_prefix(tmp_path, monkeypatch):
  monkeypatch.setattr(nemo.agent, "_live_meeting_transcript",
                      lambda history: (nemo.agent._meeting_transcript_segments(history), []))
  _, _, transcript, resumed_snapshots = _exercise_meeting_controls_and_publication(tmp_path)
  assert resumed_snapshots == [(["解除静音后的发言"], [])]
  assert transcript[0] == "静音期间只转写"


def _exercise_operator_meeting_invitation(
    tmp_path, sender, selects_voice, disconnects, expected_calls, need_mention, switch_mention,
):
  from contextlib import asynccontextmanager
  from nemo.lark.meetings import MeetingMessages

  mention_on_command = switch_mention == "off"
  if switch_mention == "off_bare":
    switch_mention = "off"
  live_card = switch_mention == "live"
  if live_card:
    switch_mention = ""
  link = "https://vc-sg.larksuite.com/j/870636296"
  shared = _command_message(link, "om_share")
  invitation = "进来一起聊两句吧"
  msg = replace(_command_message(invitation), sender_id=sender)
  end = _command_message("/exit", "om_exit")
  if need_mention or switch_mention:
    for message in (shared, msg, end):
      message.text = f"@_user_1 {message.text}"
      message.mentions = [{"key": "@_user_1", "id": "ou_bot"}]
  class MeetingChannel(_QueuedChannel):
    async def receive(self, timeout=300):
      message = await super().receive(timeout)
      if message is None:
        await asyncio.sleep(0.01)
      return message

  channel = MeetingChannel("oc_test", [shared, msg] if switch_mention or live_card else [shared, msg, end])
  channel.meeting_request = MeetingMessages(mock.Mock()).request
  bridge = mock.Mock()
  tool = mock.Mock(instruction="Only the model can select this meeting tool", bridge=None)
  mention_changed = asyncio.Event()
  policy_rejected = asyncio.Event()
  applied_policies = []
  notices = []

  async def reconfigure(*, require_wake):
    if switch_mention != "invite":
      assert not mention_changed.is_set()
    if switch_mention == "unavailable":
      raise RuntimeError("Install captain-nemo[voice-wake] in the Nemo environment.")
    applied_policies.append(require_wake)

  def save_config(*_):
    if switch_mention == "save_error":
      raise RuntimeError("Could not update the config pin")
    mention_changed.set()

  async def send_response(_channel, _chat_id, text, _db):
    notices.append(text)
    if "Could not switch the meeting's wake requirement" in text or "Could not save the @mention requirement" in text:
      policy_rejected.set()

  tool.reconfigure_wake = mock.AsyncMock(side_effect=reconfigure)
  bridge.close = mock.AsyncMock()
  prompts = []
  segments = [VoiceTranscriptEvent("user", "试一下转写"),
              VoiceTranscriptEvent("assistant", "听见了")]
  channel.update_meeting_transcript = mock.AsyncMock()
  ref = CardRef("om_live", "card_live", msg.message_id)
  card_open = asyncio.Event()
  draft_seen = asyncio.Event()
  failed_live_create = False
  first_draft = VoiceTranscriptEvent("user", "试一", False, "first")
  unfinished_draft = VoiceTranscriptEvent("user", "下一句", False, "second")
  if live_card:
    segments[0] = replace(segments[0], item_id="first")

  if live_card:
    async def update_transcript(*args, **kwargs):
      nonlocal failed_live_create
      delivery = kwargs["delivery"]
      if delivery.active_card is None:
        if not failed_live_create:
          failed_live_create = True
          raise RuntimeError("transient live card failure")
        delivery.active_card = ref
        delivery.new_messages.append(ref.message_id)
        card_open.set()
      if args[4] == [first_draft, unfinished_draft]:
        draft_seen.set()
    channel.update_meeting_transcript = mock.AsyncMock(side_effect=update_transcript)

  @asynccontextmanager
  async def meeting_voice(url, *, require_wake):
    assert url == link
    assert require_wake is need_mention
    yield tool

  async def run_turn(prompt, on_event):
    prompts.append(prompt)
    if selects_voice and tool.instruction in prompt:
      tool.bridge = bridge
      if disconnects:
        on_event(DoneEvent(0.0, {}))
      if switch_mention == "invite":
        channel._messages.append(_command_message("/mention on", "om_change_mention_policy"))
        try:
          await asyncio.wait_for(mention_changed.wait(), timeout=3)
        except TimeoutError:
          channel._messages.append(end)
          raise
    return 0.0, {}

  async def receive_voice(bridge, on_event):
    if disconnects:
      on_event(VoiceMediaStartedEvent())
    if switch_mention in {"on", "off", "unavailable", "save_error"}:
      command = _command_message("/mention off" if switch_mention == "off" else "/mention on",
                                 "om_change_during_connect")
      if mention_on_command:
        command.text = f"@_user_1 {command.text}"
        command.mentions = [{"key": "@_user_1", "id": "ou_bot"}]
      channel._messages.append(command)
      try:
        outcome = policy_rejected if switch_mention in {"unavailable", "save_error"} else mention_changed
        await asyncio.wait_for(outcome.wait(), timeout=3)
      finally:
        channel._messages.append(end)
    if live_card:
      on_event(VoiceMediaStartedEvent())
      await asyncio.sleep(0)
      channel.update_meeting_transcript.assert_not_awaited()
      on_event(replace(first_draft, text="试"))
      await asyncio.wait_for(card_open.wait(), 2)
      on_event(unfinished_draft)
      on_event(replace(first_draft, text="一"))
      await asyncio.wait_for(draft_seen.wait(), 2)
    for segment in segments:
      on_event(segment)
    if live_card:
      channel._messages.append(end)
    if disconnects:
      raise RuntimeError("media disconnected")
    if switch_mention == "invite":
      channel._messages.append(end)
    return 0.0, {}

  channel.meeting_voice = meeting_voice
  runner = _FakeAgent()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=runner), \
       mock.patch.object(runner, "run_turn", side_effect=run_turn), \
       mock.patch.object(runner, "supports_voice", return_value=True), \
       mock.patch.object(runner, "run_voice", side_effect=receive_voice) as run_voice, \
       mock.patch("nemo.agent._send_response", side_effect=send_response), \
       mock.patch("nemo.group_config.load_config", return_value={"need_mention": need_mention}), \
       mock.patch("nemo.group_config.save_config", side_effect=save_config), \
       mock.patch("nemo.guests.get_member_roles", return_value={"ou_guest": "coowner"}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6")) == 0

  assert run_voice.await_count == expected_calls
  if live_card:
    failed, first, draft, last = channel.update_meeting_transcript.await_args_list
    assert failed == first
    assert first.args[4] == [replace(first_draft, text="试")]
    assert draft.args[4] == [first_draft, unfinished_draft]
    assert last.args[3:5] == (segments, [unfinished_draft])
    assert last.kwargs["delivery"] is first.kwargs["delivery"]
    assert last.kwargs["final"] is True and last.kwargs["incomplete"] is False
  assert tool.instruction not in prompts[0]
  assert any(invitation in prompt for prompt in prompts)
  assert any(tool.instruction in prompt for prompt in prompts) == (sender == "ou_user")
  assert tool.reconfigure_wake.await_count == int(bool(switch_mention)) + int(switch_mention == "save_error")
  assert applied_policies == {
    "invite": [True], "on": [True], "off": [False], "save_error": [True, False],
  }.get(switch_mention, [])
  assert mention_changed.is_set() is (switch_mention in {"invite", "on", "off"})
  assert policy_rejected.is_set() is (switch_mention in {"unavailable", "save_error"})
  bridge.close.assert_not_awaited()
  if expected_calls:
    assert run_voice.await_args.args[0] is bridge
  if expected_calls and not live_card:
    source, url, started_at, published, drafts = channel.update_meeting_transcript.await_args.args
    assert source == msg and url == link and started_at > 0
    assert published == segments and not drafts
    assert channel.update_meeting_transcript.await_args.kwargs["final"] is True
    assert channel.update_meeting_transcript.await_args.kwargs["incomplete"] is disconnects
  if not expected_calls:
    channel.update_meeting_transcript.assert_not_awaited()
  assert all(segment.text not in prompt for segment in segments for prompt in prompts)
  return notices


def _voice_followup_after_meeting_link(
    tmp_path, *, restore_recent_match, followup_text="请跑一下测试",
    fail_second_part=False, buffer_reply=False,
):
  from contextlib import asynccontextmanager
  from nemo.lark.meetings import MeetingMessages

  link = "https://vc-sg.larksuite.com/j/870636296"
  invite = _command_message("加入会议", "om_invite")
  followup = _command_message(followup_text, "om_typed")
  exit_message = _command_message("/exit", "om_exit")
  router = MeetingMessages(mock.Mock())
  assert router.request(_command_message(link, "om_share"), link, addressed=True) is None
  started, hangup = asyncio.Event(), asyncio.Event()
  tool = mock.Mock(instruction="Available voice tool", bridge=None)

  class VoiceChannel(_QueuedChannel):
    async def receive(self, timeout=300):
      if self._messages and self._messages[0] == followup:
        await started.wait()
      if self._messages and self._messages[0] == exit_message and timeout < 300:
        hangup.set()
        await asyncio.Future()
      return await super().receive(timeout)

    def push_back(self, message):
      self._messages.insert(0, message)

    def meeting_request(self, message, text, **options):
      if restore_recent_match:
        options["explicit_only"] = False
      return router.request(message, text, **options)

    @asynccontextmanager
    async def meeting_voice(self, url, *, require_wake):
      assert url == link
      assert not require_wake
      tool.bridge = None
      yield tool

  class VoiceAgent(_FakeAgent):
    def __init__(self):
      super().__init__()
      self.prompts = []

    def supports_voice(self):
      return True

    def supports_steering(self):
      return True

    async def run_turn(self, prompt, on_event):
      self.prompts.append(prompt)
      if invite.text in prompt:
        tool.bridge = mock.Mock()
      return 0.0, {}

    async def run_voice(self, bridge, on_event):
      self.voice_callback = on_event
      started.set()
      await asyncio.wait_for(hangup.wait(), timeout=3)
      return 0.0, {}

    async def submit_steer(self, text, message_id):
      assert text == followup.text and message_id == followup.message_id
      await asyncio.to_thread(self.voice_callback, VoiceTextReplyEvent(message_id, "测试通过"))
      return SteerReceipt(message_id, disposition="consumed")

  channel = VoiceChannel("oc_test", [invite, followup, exit_message])

  async def send_reply(chat_id, source_message_id, text):
    yield "om_live_reply_first", text
    if fail_second_part:
      raise RuntimeError("second reply failed")
    yield "om_live_reply_second", "后续详情"

  async def send_all_before_recording(*args):
    sent = [part async for part in send_reply(*args)]
    for part in sent:
      yield part

  channel.send_voice_text_reply = mock.Mock(
    side_effect=send_all_before_recording if buffer_reply else send_reply)
  agent = VoiceAgent()
  with mock.patch("nemo.agent._register_msg") as register, \
       mock.patch.object(_FakeDB, "record_sent", autospec=True) as record:
    result, _ = _run_loop(channel, agent, tmp_path)
  assert result == 0
  registered = [call.args[0] for call in register.call_args_list
                if call.args[0].startswith("om_live_reply_")]
  recorded = [(call.args[1], call.kwargs) for call in record.call_args_list
              if call.args[1].startswith("om_live_reply_")]
  return channel.send_voice_text_reply, agent.prompts, registered, recorded


@pytest.mark.parametrize("followup_text", [
  "请跑一下测试",
  "这个链接还有效吗 https://vc-sg.larksuite.com/j/870636296",
  "加入会议 https://vc-sg.larksuite.com/j/870636296 需要密码吗？",
])
def test_plain_text_reaches_voice_immediately_after_a_recent_meeting_link(tmp_path, followup_text):
  reply, prompts, registered, recorded = _voice_followup_after_meeting_link(
    tmp_path, restore_recent_match=False, followup_text=followup_text)
  reply.assert_called_once_with("oc_test", "om_typed", "测试通过")
  assert all(followup_text not in prompt for prompt in prompts)
  assert registered == ["om_live_reply_first", "om_live_reply_second"]
  assert recorded == [
    ("om_live_reply_first", {"text": "测试通过", "chat_id": "oc_test"}),
    ("om_live_reply_second", {"text": "后续详情", "chat_id": "oc_test"}),
  ]


def test_control_matching_arbitrary_text_to_recent_meeting_links_queues_it(tmp_path):
  reply, prompts, _, _ = _voice_followup_after_meeting_link(tmp_path, restore_recent_match=True)
  reply.assert_not_called()
  assert any("请跑一下测试" in prompt for prompt in prompts)


def test_voice_text_reply_keeps_id_and_text_of_first_part_when_second_send_fails(tmp_path):
  _, _, registered, recorded = _voice_followup_after_meeting_link(
    tmp_path, restore_recent_match=False, fail_second_part=True)
  assert registered == ["om_live_reply_first"]
  assert recorded == [("om_live_reply_first", {"text": "测试通过", "chat_id": "oc_test"})]


def test_control_buffered_reply_delivery_loses_the_first_part_on_second_send_failure(tmp_path):
  _, _, registered, recorded = _voice_followup_after_meeting_link(
    tmp_path, restore_recent_match=False, fail_second_part=True, buffer_reply=True)
  assert registered == recorded == []


@pytest.mark.parametrize("command", ["/restart", "/exit", "/dissolve"])
def test_a_live_branch_blocks_a_daemon_ending_command(tmp_path, command):
  # 2026-12-13: a `/restart` with a fork open killed its session, the thread
  # went silent and its later messages were folded into the main chat. The
  # work survived on the branch; the conversation did not.
  channel = _QueuedChannel(
    "oc_test", [_command_message(command), _command_message("/exit", "om_end")])
  spawn = mock.Mock(return_value="/tmp/life.log")
  with mock.patch(
      "nemo.lifecycle.spawn_lifecycle_helper", spawn), \
       mock.patch(
         "nemo.lifecycle.is_editable_install", return_value=True):
    result, send_response = _run_with_forks(
      channel, ["nemo/fork-20261213-081318-dfdd1b"], tmp_path)

  assert result == 0
  spawn.assert_not_called()
  # Exactly one reply: the refusal. The following /exit really stops the
  # daemon (it is not queued behind a guard failure).
  assert send_response.await_count == 1
  text = send_response.await_args.args[2]
  assert command in text
  assert "nemo/fork-20261213-081318-dfdd1b" in text
  assert "/fork close" in text
  # And the daemon kept running: the queued command was answered, not acted on.
  assert "Stopped" not in text and "Dissolved" not in text


def test_control_without_the_guard_a_live_branch_does_not_block_exit(tmp_path):
  # Permanent control: with the guard's source of truth (branch_labels)
  # reporting nothing, /exit stops the daemon as before — so it is the label
  # list, not some other path, that the refusal above depends on.
  channel = _QueuedChannel("oc_test", [_command_message("/exit")])
  with mock.patch.object(
      _ForkManagerStub, "branch_labels", return_value=[]):
    result, send_response = _run_with_forks(
      channel, ["nemo/fork-20261213-081318-dfdd1b"], tmp_path)
  assert result == 0
  send_response.assert_not_awaited()


def test_fork_guard_text_names_every_branch():
  from nemo.commands import fork_guard_text

  text = fork_guard_text(
    "/restart", ["nemo/fork-a", "nemo/fork-b"])
  assert "`/restart`" in text
  assert "2 open branches" in text
  assert "`nemo/fork-a`" in text and "`nemo/fork-b`" in text
  assert "/fork close" in text
  one = fork_guard_text("/exit", ["a /consult branch"])
  assert "1 open branch." in one


def test_upgrade_failure_keeps_daemon_running(tmp_path):
  from nemo.lifecycle import CommandResult

  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_upgrade",
      msg_type="text",
      text="/upgrade",
      create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_exit",
      msg_type="text",
      text="/exit",
      create_time="2",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.lifecycle.is_editable_install", return_value=False), \
       mock.patch("nemo.lifecycle.run_pipx_upgrade", return_value=CommandResult(1, "bad")), \
       mock.patch("nemo.lifecycle.spawn_lifecycle_helper") as spawn, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  spawn.assert_not_called()
  assert any(
    "Upgrade failed" in call.args[2]
    for call in send_response.await_args_list
  )


def test_upgrade_success_spawns_restart_helper_and_exits(tmp_path):
  from nemo.lifecycle import CommandResult

  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_upgrade",
      msg_type="text",
      text="/upgrade",
      create_time="1",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.lifecycle.is_editable_install", return_value=False), \
       mock.patch("nemo.lifecycle.run_pipx_upgrade", return_value=CommandResult(0, "ok")), \
       mock.patch("nemo.lifecycle.spawn_lifecycle_helper", return_value="/tmp/life.log") as spawn, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  spawn.assert_called_once()
  assert any(
    "Upgrade succeeded" in call.args[2]
    for call in send_response.await_args_list
  )


def test_restart_under_supervision_does_not_spawn_helper(tmp_path, monkeypatch):
  # Under NEMO_SUPERVISED (launchd/systemd), /restart must NOT spawn its own
  # replacement — the supervisor respawns us on exit, and a second spawn races
  # it (two start cards).
  monkeypatch.setenv("NEMO_SUPERVISED", "launchd")
  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_restart",
      msg_type="text",
      text="/restart",
      create_time="1",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.lifecycle.spawn_lifecycle_helper") as spawn, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop(
      "oc_test", str(tmp_path), "claude-opus-4-6",
      agent="claude", permission_mode="acceptEdits", effort="high",
    ))

  assert result == 0
  spawn.assert_not_called()
  assert any(
    "supervisor" in call.args[2]
    for call in send_response.await_args_list
  )


def test_upgrade_under_supervision_does_not_spawn_helper(tmp_path, monkeypatch):
  from nemo.lifecycle import CommandResult

  monkeypatch.setenv("NEMO_SUPERVISED", "launchd")
  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_upgrade",
      msg_type="text",
      text="/upgrade",
      create_time="1",
    ),
  ])
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.lifecycle.is_editable_install", return_value=False), \
       mock.patch("nemo.lifecycle.run_pipx_upgrade", return_value=CommandResult(0, "ok")), \
       mock.patch("nemo.lifecycle.spawn_lifecycle_helper") as spawn, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  spawn.assert_not_called()
  assert any(
    "Upgrade succeeded" in call.args[2]
    for call in send_response.await_args_list
  )


def test_active_esc_updates_card_without_cancel_message(tmp_path):
  from nemo.channel import IncomingMessage

  class _InterruptChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_work",
          msg_type="text",
          text="work",
          create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_esc",
          msg_type="text",
          text="/esc",
          create_time="2",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_exit",
          msg_type="text",
          text="/exit",
          create_time="3",
        ),
      ])
      self._receive_count = 0
      self.updated_cards: list[object] = []

    async def receive(self, timeout=300):
      self._receive_count += 1
      if self._receive_count == 2:
        await asyncio.sleep(0.05)
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return f"om_card_{self._receive_count}"

    async def update_card(self, card_id, card):
      self.updated_cards.append(card)
      return card_id

  class _InterruptibleAgent(_FakeAgent):
    def __init__(self):
      self._interrupted = asyncio.Event()

    async def interrupt(self):
      self._interrupted.set()

    async def run_turn(self, _prompt, on_event):
      await asyncio.to_thread(
        lambda: on_event(ProgressEvent(kind="tool", summary="Read", first=True))
      )
      await self._interrupted.wait()
      await asyncio.to_thread(
        lambda: on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      )
      return 0.0, {"input_tokens": 1}

  channel = _InterruptChannel()
  send_response = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_InterruptibleAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  send_response.assert_not_awaited()
  assert any(
    card.get("header", {}).get("title", {}).get("content") == "Stopped"
    for card in channel.updated_cards
  )


def _text(text: str, n: int):
  from nemo.channel import IncomingMessage
  return IncomingMessage(
    event_type="im.message.receive_v1",
    chat_id="oc_test",
    sender_id="ou_user",
    message_id=f"om_{n}",
    msg_type="text",
    text=text,
    create_time=str(n),
  )


def _run_loop(channel, agent, project_dir, *, need_mention=False):
  """Drive one main_loop with the standard stubs; returns (result, send)."""
  send_response = mock.AsyncMock()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.group_config.load_config", return_value={"need_mention": need_mention}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(
      main_loop("oc_test", str(project_dir), "claude-opus-4-6"))
  return result, send_response


class _SignallingChannel(_QueuedChannel):
  """Queued channel that records cards and supports dissolve.

  The second ``receive`` (the in-turn watcher's first poll) is delayed so
  the turn is already running when the follow-up signal is read — without
  it the message can be swallowed by the pre-turn merge instead of the
  watcher (the esc regression test uses the same trick).
  """

  def __init__(self, messages):
    super().__init__("oc_test", messages)
    self._receive_count = 0
    self.sent_cards: list[object] = []
    self.dissolve_calls = 0

  async def receive(self, timeout=300):
    self._receive_count += 1
    if self._receive_count == 2:
      await asyncio.sleep(0.05)
    return await super().receive(timeout)

  async def send_card(self, _chat_id, card):
    self.sent_cards.append(card)
    return f"om_card_{len(self.sent_cards)}"

  async def update_card(self, card_id, card):
    self.sent_cards.append(card)
    return card_id

  async def dissolve_chat(self):
    self.dissolve_calls += 1

  def titles(self):
    return [
      (card.get("header", {}).get("title", {}).get("content") or "")
      for card in self.sent_cards
    ]


class _CancelOnInterruptAgent(_FakeAgent):
  """A turn that answers the interrupt exactly as SDKThread does.

  ``interrupt()`` sets ``_cancelled`` so the next retry-loop iteration raises
  the synthetic ``CancelledError("SDK turn cancelled")`` — the cancellation
  that used to reach the loop-level handler and tear the daemon down.
  """

  def __init__(self):
    self._interrupted = asyncio.Event()
    self.turns = 0

  async def interrupt(self):
    self._interrupted.set()

  async def run_turn(self, _prompt, on_event):
    self.turns += 1
    await asyncio.to_thread(
      lambda: on_event(ProgressEvent(kind="tool", summary="Read", first=True))
    )
    await self._interrupted.wait()
    raise asyncio.CancelledError("SDK turn cancelled")


def _run_slash_commands_in_mention_mode(tmp_path, *, active):
  bot_mention = [{"key": "@_user_1", "id": "ou_bot", "name": "Nemo"}]
  command = _command_message("/PING", "om_bare")
  messages = [
    _command_message("hello teammate", "om_chatter"),
    _command_message("/unrecognized", "om_unknown"),
    _command_message("/model/config.json", "om_path"),
    replace(command, msg_type="interactive", message_id="om_forwarded_card"),
    replace(command, sender_id="ou_uninvited", message_id="om_unauthorized"),
    replace(command, parent_id="om_teammate", thread_id="omt_topic",
            text="/PING\n\n(The user is replying to this earlier message: hello)"),
    replace(command, text="@_user_1 /ping", mentions=bot_mention, message_id="om_prefix"),
    replace(command, text="/ping @_user_1", mentions=bot_mention, message_id="om_suffix"),
    replace(command, text="@_user_1 /exit", mentions=bot_mention, message_id="om_exit"),
  ]
  if active:
    messages.insert(0, replace(command, text="@_user_1 work", mentions=bot_mention,
                               message_id="om_work"))
  channel = _SignallingChannel(messages)
  agent = _CancelOnInterruptAgent()
  with mock.patch.object(channel, "add_reaction", wraps=channel.add_reaction) as add_reaction:
    result, send = _run_loop(channel, agent, tmp_path, need_mention=True)
  assert result == 0
  assert agent.turns == int(active)
  assert "Nemo — Stopped" in channel.titles()
  for call in send.await_args_list:
    assert "🏓 Pong!" in call.args[2]
  reacted_ids = {call.args[0] for call in add_reaction.await_args_list}
  return send.await_count, reacted_ids - {"om_work", "om_exit"}


@pytest.mark.parametrize("active", [False, True], ids=["idle", "running"])
def test_slash_commands_work_with_or_without_bot_mention(tmp_path, active):
  assert _run_slash_commands_in_mention_mode(tmp_path, active=active) == (
    3, {"om_bare", "om_prefix", "om_suffix"})


@pytest.mark.parametrize("active", [False, True], ids=["idle", "running"])
def test_control_the_mention_gate_ignores_bare_slash_commands(tmp_path, active):
  with mock.patch.object(nemo.agent, "_accepts_without_mention", return_value=False):
    assert _run_slash_commands_in_mention_mode(tmp_path, active=active) == (
      2, {"om_prefix", "om_suffix"})


def test_dissolve_during_a_running_turn_still_dissolves_the_group(tmp_path):
  """A /dissolve sent mid-turn must stop the turn AND dissolve the chat.

  ``interrupt()`` makes SDKThread's retry loop raise a synthetic
  ``CancelledError``. That is a BaseException, so it escaped the branch's
  ``except Exception`` and hit the loop-level handler, which tore the daemon
  down before ``_dissolve_on_exit`` was assigned — the group was left alive
  (2026-12-12, oc_2c35c63a…).
  """
  channel = _SignallingChannel([_text("work", 1), _text("/dissolve", 2)])
  agent = _CancelOnInterruptAgent()

  result, _ = _run_loop(channel, agent, tmp_path)

  assert result == 0
  assert channel.dissolve_calls == 1, "the group was never dissolved"
  assert "Nemo — Dissolved" in channel.titles()
  assert agent.turns == 1


def test_control_without_the_swallow_a_mid_turn_dissolve_kills_the_daemon(
    tmp_path):
  """The permanent control: the old ad-hoc interrupt lets it escape."""
  channel = _SignallingChannel([_text("work", 1), _text("/dissolve", 2)])
  agent = _CancelOnInterruptAgent()

  async def _old_interrupt(coding_agent, sdk_task, timeout=10.0):
    # Exactly the pre-fix code in the exit/dissolve branch: no CancelledError
    # handling, so the turn's own cancellation reaches main_loop's handler.
    await coding_agent.interrupt()
    await asyncio.wait_for(sdk_task, timeout=timeout)
    return "clean"

  with mock.patch.object(nemo.agent, "_interrupt_and_drain", _old_interrupt):
    result, _ = _run_loop(channel, agent, tmp_path)

  assert result == 0
  assert channel.dissolve_calls == 0, "control: it DID dissolve — fix unneeded"
  assert "Nemo — Dissolved" not in channel.titles()


def test_a_turn_that_cancels_itself_does_not_tear_down_the_daemon(tmp_path):
  """A cancelled turn with no dissolve/exit signal must not kill the loop.

  An interrupt landing between SDK retry attempts raises the turn's own
  ``CancelledError``. The daemon has to treat that as "the turn is over" —
  and keep serving the next message.
  """

  class _SelfCancellingAgent(_FakeAgent):
    def __init__(self):
      self.turns = 0

    async def run_turn(self, _prompt, _on_event):
      self.turns += 1
      if self.turns == 1:
        raise asyncio.CancelledError("SDK turn cancelled")
      await asyncio.to_thread(lambda: _on_event(
        DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  channel = _SignallingChannel(
    [_text("work", 1), _text("again", 2), _text("/exit", 3)])
  agent = _SelfCancellingAgent()

  result, _ = _run_loop(channel, agent, tmp_path)

  assert result == 0
  assert agent.turns == 2, "the daemon exited instead of serving the next message"
  assert "Stopped" in channel.titles()


def test_control_a_self_cancelled_turn_is_treated_as_a_shutdown(tmp_path):
  """Permanent control: misreading the turn's cancellation as ours kills it."""
  # (Defined inside the test above's sibling so the two stay side by side.)
  class _SelfCancellingAgent(_FakeAgent):
    def __init__(self):
      self.turns = 0

    async def run_turn(self, _prompt, _on_event):
      self.turns += 1
      if self.turns == 1:
        raise asyncio.CancelledError("SDK turn cancelled")
      await asyncio.to_thread(lambda: _on_event(
        DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  channel = _SignallingChannel(
    [_text("work", 1), _text("again", 2), _text("/exit", 3)])
  agent = _SelfCancellingAgent()

  with mock.patch.object(nemo.agent, "_cancellation_is_ours",
                         return_value=True):
    result, _ = _run_loop(channel, agent, tmp_path)

  assert result == 0
  assert agent.turns == 1, "control: the loop survived — fix unneeded"


def test_an_empty_model_response_does_not_kill_the_daemon(tmp_path):
  """EmptyResponseError is a turn error, not a daemon error.

  The model returning nothing must surface as an error card and leave the
  loop able to serve the user's next message.
  """

  class _EmptyThenOkAgent(_FakeAgent):
    def __init__(self):
      self.turns = 0

    async def run_turn(self, _prompt, _on_event):
      from nemo.claude_turn import EmptyResponseError
      self.turns += 1
      if self.turns == 1:
        raise EmptyResponseError(
          "Model returned an empty response (no text, thinking, or tool use)")
      await asyncio.to_thread(lambda: _on_event(
        DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  channel = _SignallingChannel(
    [_text("work", 1), _text("again", 2), _text("/exit", 3)])
  agent = _EmptyThenOkAgent()

  result, _ = _run_loop(channel, agent, tmp_path)

  assert result == 0
  assert agent.turns == 2
  assert "Error" in channel.titles()


def test_done_card_thinking_preserves_working_answer_steps(tmp_path):
  """Done-card Thinking should keep the same answer-grouped timeline that was
  visible while working; the final answer is duplicated into the body, not
  removed from the collapsible panel."""

  class _TimelineChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_work",
          msg_type="text",
          text="work",
          create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_exit",
          msg_type="text",
          text="/exit",
          create_time="2",
        ),
      ])
      self.updated_cards: list[object] = []
      self._done_rendered = False

    async def receive(self, timeout=300):
      if self._messages and self._messages[0].text == "/exit":
        for _ in range(300):
          if self._done_rendered:
            break
          await asyncio.sleep(0.01)
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, card):
      self.updated_cards.append(card)
      if cards.is_done_card(card):
        self._done_rendered = True
      return card_id

  class _TimelineAgent(_FakeAgent):
    def trailing_note(self, _session_id):
      return ""

    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))
        on_event(AnswerEvent("First visible draft"))
        on_event(ProgressEvent(kind="tool", summary="Edit: b.py"))
        on_event(AnswerEvent("Final visible answer"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _TimelineChannel()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_TimelineAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  done_cards = [card for card in channel.updated_cards
                if cards.is_done_card(card)]
  assert done_cards
  done_card = done_cards[-1]
  elements = done_card["body"]["elements"]
  assert elements[1]["content"] == "Final visible answer"
  panel = next(e for e in elements if e.get("tag") == "collapsible_panel")
  assert panel["header"]["title"]["content"].startswith("Worked for ")
  assert "First visible draft" in repr(panel)
  assert "Final visible answer" in repr(panel)


def test_the_live_preview_restarts_at_each_assistant_message(tmp_path):
  """A delta that carries ``reset`` (the first of a new assistant message)
  REPLACES the preview. Without it the narration emitted before a tool call
  stays glued to the front of the streamed answer, and the user watches a
  sentence the model never wrote while the real answer streams."""

  class _LiveChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_work",
          msg_type="text",
          text="work",
          create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_exit",
          msg_type="text",
          text="/exit",
          create_time="2",
        ),
      ])
      self.live: list[str] = []
      self._done_rendered = False

    async def receive(self, timeout=300):
      if self._messages and self._messages[0].text == "/exit":
        for _ in range(300):
          if self._done_rendered:
            break
          await asyncio.sleep(0.01)
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, card):
      if cards.is_done_card(card):
        self._done_rendered = True
      return card_id

    async def live_turn_answer(self, _ref, text, *, elapsed=0):
      self.live.append(text)

  class _DeltaAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))
        on_event(AnswerDeltaEvent(delta="I'll read it.", reset=True))
        on_event(AnswerEvent("I'll read it."))
        on_event(ProgressEvent(kind="tool", summary="Edit: b.py"))
        # >= 40 new chars, so the agent's throttle forwards it regardless
        # of timing — the assertion must not depend on the wall clock.
        huge = "The answer is here: " * 3
        on_event(AnswerDeltaEvent(delta=huge, reset=True))
        on_event(AnswerDeltaEvent(delta=" Done."))
        on_event(AnswerEvent((huge + " Done.").strip()))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _LiveChannel()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_DeltaAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # No frame ever contains the previous message glued to the new one.
  assert channel.live
  assert not any("I'll read it.The answer" in text for text in channel.live)
  assert channel.live[-1] == "The answer is here: " * 3 + " Done."


class _ThinkingAgent(_FakeAgent):
  """A thinking block, a silent stretch, then the final answer."""

  async def run_turn(self, _prompt, on_event):
    def _think():
      on_event(ProgressEvent(
        kind="thinking",
        summary="先确认 header 有没有意义。" * 12 + " 正在检查 cards.py 的预览",
        first=True))

    def _rest():
      on_event(AnswerEvent("final"))
      on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

    await asyncio.to_thread(_think)
    await asyncio.sleep(0.2)
    await asyncio.to_thread(_rest)
    return 0.0, {"input_tokens": 1}


def test_the_preview_follows_the_newest_thinking_while_reasoning(tmp_path):
  """The ⏱ line must track THINKING, not freeze on an old answer.

  A reasoning block produces no answer deltas, so the preview used to sit on
  an old narration (or stay blank) while the Thinking panel grew — the user
  read it as "preview doesn't change even though thinking updates a lot".
  The newest thinking's TAIL now owns the line (grey, so it never reads as
  the answer), and the elapsed clock keeps repainting it through a silent
  stretch. The next answer delta replaces it.
  """

  class _PreviewChannel(_ClockChannel):
    def __init__(self):
      super().__init__()
      self.live: list[str] = []

    async def live_turn_answer(self, _ref, text, *, elapsed=0):
      self.live.append(text)

  channel = _PreviewChannel()
  _run_clock_turn(tmp_path, channel, agent=_ThinkingAgent())

  # The thinking block was pushed onto the ⏱ line, grey + tail-truncated.
  assert channel.live
  first = channel.live[0]
  assert first.startswith("<font color='grey'>")
  assert "正在检查 cards.py" in first
  assert "先确认 header 有没有意义" * 12 not in first  # head was elided
  # The clock repaints that same preview while the model is silent.
  assert any(tick and tick.startswith("<font color='grey'>")
             for tick in channel.tick_previews)
  assert all(title.startswith("Thinking for ") for title in channel.ticks)
  # The answer replaces the thinking preview once it arrives.
  assert channel.live[-1] == "final"


class _ClockChannel(_QueuedChannel):
  """Entity-ready fake that records every elapsed-clock repaint."""

  def __init__(self):
    super().__init__("oc_test", [
      IncomingMessage(
        event_type="im.message.receive_v1",
        chat_id="oc_test",
        sender_id="ou_user",
        message_id="om_work",
        msg_type="text",
        text="work",
        create_time="1",
      ),
      IncomingMessage(
        event_type="im.message.receive_v1",
        chat_id="oc_test",
        sender_id="ou_user",
        message_id="om_exit",
        msg_type="text",
        text="/exit",
        create_time="2",
      ),
    ])
    self.ticks: list[str] = []
    self.tick_previews: list[str | None] = []
    self.working_updates = 0
    self._done_rendered = False

  async def send_turn_card(self, _chat_id, _card):
    return CardRef(message_id="om_card", card_id="card_1")

  async def update_turn_card(self, ref, card, *, force=False):
    if force and cards.is_done_card(card):
      self._done_rendered = True
    if not force:
      self.working_updates += 1
    return ref

  async def receive(self, timeout=300):
    # The signal watcher reads this queue DURING the turn, and any message it
    # finds would auto-esc the turn. Hold the queued /exit back until the
    # Done card has been written, exactly like _LiveChannel does.
    if self._messages and self._messages[0].text == "/exit":
      for _ in range(2000):
        if self._done_rendered:
          break
        await asyncio.sleep(0.01)
    return await super().receive(timeout)

  async def tick_entity_clock(self, _ref, content, *, preview=None, answer_summary=""):
    self.ticks.append(content)
    self.tick_previews.append(preview)
    return True


class _SilentAgent(_FakeAgent):
  """One progress event, then a silent stretch several clock ticks long."""

  async def run_turn(self, _prompt, on_event):
    def _first():
      on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))

    def _rest():
      on_event(AnswerEvent("done"))
      on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

    await asyncio.to_thread(_first)
    # No event of ANY kind arrives here — a long tool call.
    await asyncio.sleep(2.2)
    await asyncio.to_thread(_rest)
    return 0.0, {"input_tokens": 1}


def _run_clock_turn(tmp_path, channel, agent=None) -> None:
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent",
                  return_value=agent or _SilentAgent()), \
       mock.patch("nemo.agent.CARDKIT_CLOCK_INTERVAL", 0.05), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-6")) == 0


def test_the_elapsed_clock_ticks_through_a_silent_turn(tmp_path):
  """The ⏱ line must advance on its own during a silent stretch.

  Repainting the status element only when the turn emits an event froze the
  number and made the next event LEAP it two or three seconds forward, which
  the user read as "过了一秒它写了两秒" — every value was a true second count,
  the cadence was not (2026-12-12, oc_623b670a…). The clock repaints the
  status once a second (here 50ms) so the number moves like a clock.
  """
  channel = _ClockChannel()
  _run_clock_turn(tmp_path, channel)

  assert channel.working_updates >= 1  # the first event still painted the card
  assert len(channel.ticks) >= 5
  # The repaint carries the CURRENT elapsed time, not the frozen first value.
  assert any(c in ("Working for 1s", "Working for 2s") for c in channel.ticks)


def test_main_turn_passes_visible_prompt_and_answer_to_the_list_preview(tmp_path):
  class _SummaryChannel(_ClockChannel):
    def __init__(self):
      super().__init__()
      self._messages[0].text = "检查图片\n[image: /tmp/downloaded.png]"
      self._messages[0].display_text = "检查图片"
      self.saw_reasoning = asyncio.Event()
      self.saw_answer_summary = asyncio.Event()
      self.summary_values = []

    async def send_turn_card(self, chat_id, card):
      self.summary_values.append(card["config"]["summary"]["content"])
      return await super().send_turn_card(chat_id, card)

    async def tick_entity_clock(self, ref, content, *, preview=None, answer_summary=""):
      if preview and "reasoning text" in preview:
        self.summary_values.append(answer_summary)
        self.saw_reasoning.set()
      if answer_summary:
        self.summary_values.append(answer_summary)
        self.saw_answer_summary.set()
      return True

  channel = _SummaryChannel()

  class _SummaryAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      await asyncio.to_thread(on_event, ProgressEvent(
        kind="thinking", summary="reasoning text", first=True))
      await asyncio.wait_for(channel.saw_reasoning.wait(), timeout=5)
      await asyncio.to_thread(on_event, AnswerEvent("**检查完成。**"))
      await asyncio.wait_for(channel.saw_answer_summary.wait(), timeout=5)
      await asyncio.to_thread(on_event, DoneEvent(cost=0.0, usage={}))
      return 0.0, {}

  _run_clock_turn(tmp_path, channel, agent=_SummaryAgent())

  assert channel.summary_values[0] == "检查图片"
  assert "" in channel.summary_values[1:]
  assert channel.summary_values[-1] == "检查完成。"


def test_control_without_the_clock_a_silent_turn_produces_no_repaint(tmp_path):
  """Permanent control: disarm the ticker and the SAME turn repaints nothing
  between its first event and Done — the frozen-then-leaping line the user
  reported."""
  async def _no_clock(*_args, **_kwargs):
    return None

  channel = _ClockChannel()
  with mock.patch("nemo.agent._run_elapsed_clock", _no_clock):
    _run_clock_turn(tmp_path, channel)

  assert channel.working_updates >= 1
  assert channel.ticks == []


def _clock_write_order_at_turn_end(tmp_path) -> list[str]:
  class _InFlightClockChannel(_ClockChannel):
    def __init__(self):
      super().__init__()
      self.write_lock = asyncio.Lock()
      self.clock_started = asyncio.Event()
      self.final_started = asyncio.Event()
      self.writes: list[str] = []
      self.clock_request: asyncio.Task[None] | None = None

    async def _send_clock_patch(self):
      self.clock_started.set()
      await self.final_started.wait()
      self.writes.append("clock PATCH")

    async def tick_entity_clock(self, _ref, _content, *, preview=None, answer_summary=""):
      async with self.write_lock:
        # Like the urllib worker, this request survives cancellation of the
        # coroutine that owns the entity write lock.
        self.clock_request = asyncio.create_task(self._send_clock_patch())
        await asyncio.shield(self.clock_request)
        return True

    async def stream_turn_answer(self, ref, _text, *, elapsed=0):
      self.final_started.set()
      async with self.write_lock:
        self.writes.append("final answer PATCH")
      assert self.clock_request is not None
      await self.clock_request
      return ref

  channel = _InFlightClockChannel()

  class _AgentFinishingDuringClockPatch(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      await asyncio.to_thread(on_event, ProgressEvent(
        kind="tool", summary="Read: a.py", first=True))
      await asyncio.wait_for(channel.clock_started.wait(), timeout=3)
      await asyncio.to_thread(on_event, AnswerEvent("done"))
      on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      return 0.0, {"input_tokens": 1}

  _run_clock_turn(tmp_path, channel, agent=_AgentFinishingDuringClockPatch())
  assert channel._done_rendered
  return channel.writes


def test_turn_end_keeps_the_clock_write_lock_until_the_request_finishes(tmp_path):
  assert _clock_write_order_at_turn_end(tmp_path) == [
    "clock PATCH", "final answer PATCH"]


def test_control_cancelling_the_active_clock_lets_the_final_answer_overtake_it(
    tmp_path):
  def _cancel_clock(clock, task):
    clock.finished = True
    if task is not None:
      task.cancel()

  with mock.patch("nemo.agent._ElapsedClock.finish", _cancel_clock):
    assert _clock_write_order_at_turn_end(tmp_path) == [
      "final answer PATCH", "clock PATCH"]


class _RolloverChannel(_ClockChannel):
  """Emulates the REAL channel's rollover contract: a ``force=True`` write
  FINISHES that card (later ticks skip it, never repaint), and
  ``send_turn_card`` hands out a NEW ref. The agent must therefore re-read
  the live ref instead of ticking the frozen card forever."""

  def __init__(self):
    super().__init__()
    self.sends = 0
    self.finished: set[str] = set()
    self.ticks_by_ref: list[tuple[str, str]] = []
    self.done_title = ""

  async def send_turn_card(self, _chat_id, _card):
    self.sends += 1
    return CardRef(message_id=f"om_card{self.sends}",
                   card_id=f"card_{self.sends}")

  async def update_turn_card(self, ref, card, *, force=False):
    if force:
      self.finished.add(ref.message_id)
    if cards.is_done_card(card):
      self.done_title = card["body"]["elements"][0]["header"]["title"]["content"]
    return await super().update_turn_card(ref, card, force=force)

  async def tick_entity_clock(self, ref, content, *, preview=None, answer_summary=""):
    if ref.message_id in self.finished:
      return True  # the real channel: a final card is skipped, not stopped
    self.ticks_by_ref.append((ref.message_id, content))
    return True


class _RolloverAgent(_FakeAgent):
  """Two steps with a silent stretch on either side: the SECOND step crosses
  the rollover threshold, so the working card is frozen and reissued."""
  async def run_turn(self, _prompt, on_event):
    def _first():
      on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))

    def _second():
      on_event(ProgressEvent(kind="thinking", summary="Reviewing the result"))

    def _rest():
      on_event(AnswerEvent("done"))
      on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

    await asyncio.to_thread(_first)
    await asyncio.sleep(1.0)
    await asyncio.to_thread(_second)
    await asyncio.sleep(1.0)
    await asyncio.to_thread(_rest)
    return 0.0, {"input_tokens": 1}


def test_the_clock_survives_a_rollover(tmp_path):
  """A mid-turn rollover freezes part 1 with ``force=True`` — the same write
  shape as a final card. The clock must NOT treat that as "turn over" and
  stop: it has to keep ticking, on the NEW part. Making a finished card end
  the clock froze the ⏱ line for the rest of every rolled-over turn."""
  channel = _RolloverChannel()
  renders = {"n": 0}

  def _roll_over_on_the_second_render(_card, _limit):
    # Roll over exactly ONCE (on the render that holds both steps). An
    # always-True stub would roll again on the answer step, turning the
    # answer itself into yet another part.
    renders["n"] += 1
    return renders["n"] == 2

  with mock.patch("nemo.agent.cards.card_exceeds_rollover",
                  side_effect=_roll_over_on_the_second_render):
    _run_clock_turn(tmp_path, channel, agent=_RolloverAgent())

  assert channel.sends == 2  # the rollover really happened
  refs = [ref for ref, _ in channel.ticks_by_ref]
  assert "om_card1" in refs  # ticks before the rollover
  assert "om_card2" in refs  # and after it — the clock did not die
  # The frozen first part is never repainted; the new one carries the clock.
  assert refs.count("om_card2") >= 3
  # The only tool call was on part 1. The whole turn still counts as work.
  assert all(title.startswith("Working for ") for _, title in channel.ticks_by_ref)
  assert channel.done_title.startswith("Worked for ")


class _ToolThenThinkingAgent(_FakeAgent):
  """One tool step, then the turn moves on to thinking (no tool)."""
  async def run_turn(self, _prompt, on_event):
    def _tool():
      on_event(ProgressEvent(kind="tool", summary="Bash: ls", first=True))

    def _thinking():
      on_event(ProgressEvent(kind="thinking", summary="pondering"))

    def _rest():
      on_event(AnswerEvent("done"))
      on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

    await asyncio.to_thread(_tool)
    await asyncio.sleep(0.8)
    await asyncio.to_thread(_thinking)
    await asyncio.sleep(0.8)
    await asyncio.to_thread(_rest)
    return 0.0, {"input_tokens": 1}


def test_the_status_banner_tracks_the_current_activity(tmp_path):
  """The clock repaints the status line every second, so it must be handed
  the CURRENT activity: once a thinking step arrives, the last tool is over
  and the banner must stop naming it — otherwise the tool line reappears a
  second after the event that removed it."""
  passed: list[str | None] = []
  orig = cards.entity_status_content

  def _record(**kwargs):
    passed.append(kwargs.get("current_tool"))
    return orig(**kwargs)

  channel = _ClockChannel()
  with mock.patch("nemo.agent.cards.entity_status_content", _record):
    _run_clock_turn(tmp_path, channel, agent=_ToolThenThinkingAgent())

  assert "Bash: ls" in passed  # the banner did name the running tool
  assert not passed[-1]  # and cleared it once the turn moved on


def test_control_a_sticky_tool_keeps_the_banner_after_the_turn_moves_on(tmp_path):
  """Permanent control: emulate the OLD behaviour (every repaint reused the
  last tool the turn ever saw) at the one point the agent feeds the status
  builder, and the banner never clears — the flicker/stale line this fix
  removes."""
  orig = cards.entity_status_content
  sticky: dict[str, str] = {}
  statuses: list[str] = []

  def _sticky(**kwargs):
    if kwargs.get("current_tool"):
      sticky["last"] = kwargs["current_tool"]
    kwargs["current_tool"] = sticky.get("last") or ""
    out = orig(**kwargs)
    statuses.append(out)
    return out

  channel = _ClockChannel()
  with mock.patch("nemo.agent.cards.entity_status_content", _sticky):
    _run_clock_turn(tmp_path, channel, agent=_ToolThenThinkingAgent())

  assert sticky.get("last") == "Bash: ls"
  # The old behaviour keeps the tool in EVERY later status render.
  assert statuses
  assert "`Bash: ls`" in statuses[-1]


def test_control_without_the_reset_the_preview_is_glued(tmp_path):
  """Permanent control: the SAME deltas with ``reset`` cleared produce the
  glued prefix — the failure this pins. (The control emits the deltas the
  way a stream WITHOUT message boundaries would: one continuous buffer.)"""

  class _LiveChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_work",
          msg_type="text",
          text="work",
          create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test",
          sender_id="ou_user",
          message_id="om_exit",
          msg_type="text",
          text="/exit",
          create_time="2",
        ),
      ])
      self.live: list[str] = []
      self._done_rendered = False

    async def receive(self, timeout=300):
      if self._messages and self._messages[0].text == "/exit":
        for _ in range(300):
          if self._done_rendered:
            break
          await asyncio.sleep(0.01)
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, card):
      if cards.is_done_card(card):
        self._done_rendered = True
      return card_id

    async def live_turn_answer(self, _ref, text, *, elapsed=0):
      self.live.append(text)

  class _NoResetAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))
        huge = "The answer is here: " * 3
        on_event(AnswerDeltaEvent(delta="I'll read it.", reset=False))
        on_event(AnswerDeltaEvent(delta=huge, reset=False))
        on_event(AnswerEvent(huge.strip()))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _LiveChannel()
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent",
                  return_value=_NoResetAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  assert any("I'll read it.The answer" in text for text in channel.live)


def test_fork_command_during_turn_opens_fork(tmp_path):
  """A `/fork <prompt>` sent during a running turn is inline-dispatched to
  ForkManager.open (fire-and-forget) — without restarting the main client or
  blocking the turn. Validates the agent.py → ForkManager wiring."""
  from nemo.channel import IncomingMessage

  spy = _RecordingForkManager()

  class _ForkCmdChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_fork",
                        msg_type="text",
                        text="/fork --isolated investigate the bug",
                        create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])
      self._n = 0

    async def receive(self, timeout=300):
      self._n += 1
      if self._n == 2:  # let the main turn establish before /fork
        await asyncio.sleep(0.05)
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  class _BlockingAgent(_FakeAgent):
    def __init__(self):
      self._interrupted = asyncio.Event()

    async def interrupt(self):
      self._interrupted.set()

    async def run_turn(self, _prompt, on_event):
      await asyncio.to_thread(
        lambda: on_event(ProgressEvent(kind="tool", summary="Read", first=True)))
      await self._interrupted.wait()
      await asyncio.to_thread(
        lambda: on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  channel = _ForkCmdChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_BlockingAgent()), \
       mock.patch("nemo.agent.ForkManager", return_value=spy), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  assert len(spy.opened) == 1, f"expected one fork open, got {spy.opened}"
  assert spy.opened[0]["prompt"] == "investigate the bug"
  assert spy.opened[0]["anchor_msg_id"] == "om_fork"
  # `/fork` is the writable command; `/consult` is the read-only one. The
  # MODE flags must survive the token the loop decodes — a transposition
  # here would open the sandboxed branch for a default `/fork` (or worse).
  assert spy.opened[0]["writable"] is True
  assert spy.opened[0]["fresh"] is False
  assert spy.opened[0]["isolated"] is True


def test_an_idle_consult_fresh_command_carries_its_flags(tmp_path):
  """The IDLE dispatch site (a command sent while no turn is running) shares
  the same decode — covered separately because the loop has two sites."""
  from nemo.channel import IncomingMessage

  spy = _RecordingForkManager()
  channel = _QueuedChannel("oc_test", [
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_c",
                    msg_type="text", text="/consult --fresh review it",
                    create_time="1"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_exit",
                    msg_type="text", text="/exit", create_time="2"),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent.ForkManager", return_value=spy), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  assert len(spy.opened) == 1, f"expected one fork open, got {spy.opened}"
  assert spy.opened[0]["prompt"] == "review it"
  assert spy.opened[0]["writable"] is False
  assert spy.opened[0]["fresh"] is True
  assert spy.opened[0]["isolated"] is False


def test_commands_inside_a_branch_thread_act_on_the_branch(tmp_path):
  """A MAIN-chat command typed in a live branch thread must not reach the
  branch model as a prompt and must not touch the main session: it is refused
  in the thread. `/esc` stops that branch's turn, and a plain follow-up is
  routed to it as before."""
  from nemo.channel import IncomingMessage

  class _LiveBranchManager:
    def __init__(self, *_a, **_k):
      self.noticed = []
      self.routed = []
      self.interrupted = []
      self.cleared = []
      self.merged = []
      self.decisions = []

    def get(self, thread_id):
      return object() if thread_id == "omt_live" else None

    def dormant_branch(self, _thread_id):
      return None

    async def notice_dormant(self, _info):
      raise AssertionError("no dormant branch in this test")

    def count(self):
      return 1

    def branch_labels(self):
      # Routing-only stub: the queued `/exit` terminator must actually stop
      # the loop, so no branch is reported to the shutdown guard.
      return []

    async def open(self, **_kwargs):
      raise AssertionError("/fork must not open another branch here")

    async def notice(self, thread_id, text):
      self.noticed.append((thread_id, text))

    def active_turn(self, _thread_id):
      return 7

    async def interrupt(self, thread_id, expect_seq=None):
      self.interrupted.append(thread_id)
      return True

    def route(self, thread_id, prompt, message_id="", *, steer=True, prompt_summary=None):
      self.routed.append((thread_id, prompt, message_id))
      return True

    async def close(self, _thread_id):
      return False

    async def merge(self, thread_id, message_id):
      self.merged.append((thread_id, message_id))

    async def branch_action(self, action, message_id):
      self.decisions.append((action, message_id))
      return True

    async def clear(self, thread_id):
      # `/clear` in a branch is the BRANCH's clear: routed here, never the
      # main session's __clear__.
      self.cleared.append(thread_id)
      return True

    async def shutdown(self):
      pass

  spy = _LiveBranchManager()

  messages = [
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_a",
                    thread_id="omt_live", msg_type="text",
                    text="/model claude-opus-4-6", create_time="1"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_b",
                    thread_id="omt_live", msg_type="text",
                    text="/esc try the other file", create_time="2"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_clear",
                    thread_id="omt_live", msg_type="text",
                    text="/clear", create_time="3"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_c",
                    thread_id="omt_live", msg_type="text",
                    text="now run the tests", create_time="4"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_merge",
                    thread_id="omt_live", msg_type="text",
                    text="/fork merge", create_time="5"),
    IncomingMessage(event_type="card.action.trigger", chat_id="oc_test",
                    operator_id="ou_user", message_id="om_decision",
                    action_value={"action": "fork_close:cancel"}),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_exit", msg_type="text",
                    text="/exit", create_time="6"),
  ]

  class _BranchChannel(_QueuedChannel):
    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel",
                  return_value=_BranchChannel("oc_test", messages)), \
       mock.patch("nemo.agent.build_coding_agent",
                  return_value=_FakeAgent()), \
       mock.patch("nemo.agent.ForkManager", return_value=spy), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # `/model` refused in the thread, never sent to the branch as a prompt.
  assert len(spy.noticed) == 1, spy.noticed
  thread_id, text = spy.noticed[0]
  assert thread_id == "omt_live"
  assert "main-chat command" in text
  assert "/model claude-opus-4-6" not in [r[1] for r in spy.routed]
  # `/esc <text>` interrupts the branch, then sends the text as a follow-up.
  assert spy.interrupted == ["omt_live"]
  # Both call sites pass the user's message id through, so the branch can
  # put its THINKING / OneSecond reactions on that exact message.
  assert spy.routed == [("omt_live", "try the other file", "om_b"),
                        ("omt_live", "now run the tests", "om_c")]
  # `/clear` acts on the branch, not on the main daemon session.
  assert spy.cleared == ["omt_live"]
  assert spy.merged == [("omt_live", "om_merge")]
  assert spy.decisions == [("fork_close:cancel", "om_decision")]


def test_close_in_a_dead_branch_thread_says_it_already_ended(tmp_path):
  """A `/fork close` in a thread whose branch is gone (closed twice, or after
  a daemon restart) must not answer "send it inside the branch's thread" —
  the user IS in it. It says the branch already ended and names `git branch`."""
  class _NoBranchManager:
    def __init__(self, *_a, **_k):
      pass

    def get(self, _thread_id):
      return None  # no live branch for any thread

    def dormant_branch(self, _thread_id):
      return None  # and no persisted branch either

    async def notice_dormant(self, _info):
      raise AssertionError("must not notice a dormant branch")

    def count(self):
      return 0

    def branch_labels(self):
      return []

    async def open(self, **_kwargs):
      raise AssertionError("must not open")

    async def notice(self, *_a):
      raise AssertionError("must not notice")

    async def interrupt(self, _thread_id):
      return False

    def route(self, _thread_id, _prompt, message_id="", *, prompt_summary=None):
      raise AssertionError("must not route")

    async def close(self, _thread_id):
      return False

    async def shutdown(self):
      pass

  sent = []

  class _CaptureChannel(_QueuedChannel):
    async def send_card(self, _chat_id, card):
      sent.append(str(card))
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  messages = [
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_a",
                    thread_id="omt_dead", msg_type="text",
                    text="/fork close", create_time="1"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_exit", msg_type="text",
                    text="/exit", create_time="2"),
  ]

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel",
                  return_value=_CaptureChannel("oc_test", messages)), \
       mock.patch("nemo.agent.build_coding_agent",
                  return_value=_FakeAgent()), \
       mock.patch("nemo.agent.ForkManager",
                  return_value=_NoBranchManager()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-6")) == 0

  body = "\n".join(sent)
  # Truthful in both directions: the command did not come from a live branch,
  # but a thread_id alone cannot prove the branch died (topic groups stamp
  # every message), so it must not assert one.
  assert "already ended" not in body, body
  assert "No branch is open here" in body, body
  assert "git branch" in body, body


def test_a_message_in_a_restarted_branchs_thread_goes_to_its_dormant_notice(
  tmp_path,
):
  """A branch's Lark thread outlives the daemon that ran its session. After a
  restart the thread has no live ForkSession, but the branch's work is still
  in git — the message is answered in the THREAD (what happened + how to
  merge), never routed into the main conversation out of context."""
  from nemo.channel import IncomingMessage
  from nemo.fork import ForkInfo

  info = ForkInfo(
    fork_id="20261221-113752-6b75f2", thread_id="omt_old",
    root_msg_id="om_root", anchor_msg_id="om_anchor", chat_id="oc_test",
    branch="nemo/fork-20261221-113752-6b75f2", worktree="",
    project="/proj", base="e84add2aacf0", writable=True, isolated=False,
    closing=False, prompt0="watch the build", dormant=True)

  class _DormantBranchManager:
    def __init__(self, *_a, **_k):
      self.noticed = []

    def get(self, _thread_id):
      return None

    def dormant_branch(self, thread_id):
      return info if thread_id == "omt_old" else None

    async def notice_dormant(self, branch_info):
      self.noticed.append(branch_info)

    def count(self):
      return 0

    def branch_labels(self):
      return []

    async def open(self, **_kwargs):
      raise AssertionError("must not open")

    def route(self, *_a):
      raise AssertionError("a dormant branch must not route a model turn")

    async def shutdown(self):
      pass

  spy = _DormantBranchManager()

  messages = [
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_a",
                    thread_id="omt_old", msg_type="text",
                    text="keep going please", create_time="1"),
    IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                    sender_id="ou_user", message_id="om_exit", msg_type="text",
                    text="/exit", create_time="2"),
  ]

  sent = []

  class _CaptureChannel(_QueuedChannel):
    async def send_card(self, _chat_id, card):
      sent.append(str(card))
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel",
                  return_value=_CaptureChannel("oc_test", messages)), \
       mock.patch("nemo.agent.build_coding_agent",
                  return_value=_FakeAgent()), \
       mock.patch("nemo.agent.ForkManager", return_value=spy), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-6")) == 0

  assert spy.noticed == [info]
  assert not any("keep going please" in s for s in sent), sent


def _run_in_turn_steering_authorization(tmp_path, *, filter_senders):
  """With autoesc off and a steering-capable agent, a plain follow-up sent
  mid-turn first gets the `OneSecond` pending ack (uniform pre-absorb
  behavior), then — once it is injected into the RUNNING turn (steer/absorb)
  — its ack is swapped to `Get`. No `SaluteFace`/`CheckMark`."""
  steered: list[str] = []
  steer_seen = asyncio.Event()
  turn_done = asyncio.Event()

  class _SteeringAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steered.append(text)
      if text == "also handle the edge case":
        steer_seen.set()
      return True

    async def run_turn(self, _prompt, on_event):
      await asyncio.to_thread(
        lambda: on_event(ProgressEvent(kind="tool", summary="Read", first=True)))
      await steer_seen.wait()  # block until a follow-up steers this turn
      await asyncio.to_thread(
        lambda: on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      turn_done.set()
      return 0.0, {"input_tokens": 1}

  class _SteerChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_uninvited", message_id="om_uninvited",
                        msg_type="text", text="an unrelated message", create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_steer",
                        msg_type="text", text="also handle the edge case",
                        create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])
      self._n = 0

    async def receive(self, timeout=300):
      self._n += 1
      if self._n == 2:  # let the turn establish before steering
        await asyncio.sleep(0.05)
      if self._n == 4:  # hold /exit until the steered turn has finished
        await turn_done.wait()
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _SteerChannel()

  sender_guard = nemo.agent._ignore_user_sender if filter_senders else lambda *_: False
  with mock.patch("nemo.agent._ignore_user_sender", sender_guard), \
       mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_SteeringAgent()), \
       mock.patch.object(_FakeChannel, "add_reaction") as add_reaction, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "gpt-5.4", agent="codex"))

  assert result == 0
  if filter_senders:
    assert steered == ["also handle the edge case"]
  else:
    assert steered == ["an unrelated message", "also handle the edge case"]
  calls = [c.args for c in add_reaction.await_args_list]
  # Pre-absorb: OneSecond pending ack (same as a queued message).
  assert ("om_steer", "OneSecond") in calls
  # Absorbed into the turn: swapped to Get.
  assert ("om_steer", "Get") in calls
  assert calls.index(("om_steer", "OneSecond")) < calls.index(("om_steer", "Get"))
  # No SaluteFace/CheckMark anymore.
  assert ("om_steer", "SaluteFace") not in calls
  assert ("om_steer", "CheckMark") not in calls


def test_message_during_turn_steers_instead_of_queuing(tmp_path):
  _run_in_turn_steering_authorization(tmp_path, filter_senders=True)


def test_control_in_turn_sender_gate_prevents_uninvited_steering(tmp_path):
  _run_in_turn_steering_authorization(tmp_path, filter_senders=False)


def test_steered_turn_shows_both_answers_in_the_done_body(tmp_path):
  """A steer makes the CLI answer a SECOND question in the same turn.

  Only the last answer step became the Done card's body, so the reply to the
  first question was demoted into the collapsible Thinking panel — the user
  saw their first answer "buried" (2026-10-29, oc_956058b1…). Both answers
  must stay in the body, separated by a rule.
  """
  steer_seen = asyncio.Event()
  turn_done = asyncio.Event()
  cards_sent: list[dict] = []

  class _SteeringAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, _text):
      steer_seen.set()
      return True

    async def run_turn(self, _prompt, on_event):
      def _first():
        on_event(ProgressEvent(kind="tool", summary="Bash", first=True))
        on_event(AnswerEvent("answering the first question"))
      await asyncio.to_thread(_first)
      await steer_seen.wait()

      def _second():
        on_event(AnswerEvent("answering the second question"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_second)
      turn_done.set()
      return 0.0, {"input_tokens": 1}

  class _SteerChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_q1",
                        msg_type="text", text="first question", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_q2",
                        msg_type="text", text="second question", create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])
      self._n = 0

    def push_back(self, message):
      self._messages.insert(0, message)

    async def receive(self, timeout=300):
      self._n += 1
      if self._n == 2:  # let the turn establish before steering
        await asyncio.sleep(0.05)
      if self._n == 3:  # hold /exit until the steered turn has finished
        await turn_done.wait()
      return await super().receive(timeout)

    async def send_card(self, _chat_id, card):
      cards_sent.append(card)
      return "om_card"

    async def update_card(self, card_id, card):
      cards_sent.append(card)
      return card_id

  channel = _SteerChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_SteeringAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  done = [c for c in cards_sent if cards.is_done_card(c)]
  assert done, "no Done card"
  body = done[-1]["body"]["elements"]
  contents = [e.get("content", "") for e in body]
  # Both answers are in the body; the panel is a separate collapsible element.
  assert "answering the first question" in contents
  assert "answering the second question" in contents
  first_i = contents.index("answering the first question")
  second_i = contents.index("answering the second question")
  assert first_i < second_i
  kinds = [e.get("tag") for e in body]
  assert "hr" in kinds[first_i:second_i + 1], kinds


def test_control_only_the_last_answer_reaches_the_done_body(tmp_path):
  """Control for the test above: without the steer snapshot the first answer
  never reaches the body, which is the bug being fixed."""
  steer_seen = asyncio.Event()
  turn_done = asyncio.Event()
  cards_sent: list[dict] = []

  class _SteeringAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, _text):
      steer_seen.set()
      return True

    async def run_turn(self, _prompt, on_event):
      def _first():
        on_event(ProgressEvent(kind="tool", summary="Bash", first=True))
        on_event(AnswerEvent("answering the first question"))
      await asyncio.to_thread(_first)
      await steer_seen.wait()

      def _second():
        on_event(AnswerEvent("answering the second question"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_second)
      turn_done.set()
      return 0.0, {"input_tokens": 1}

  class _SteerChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_q1",
                        msg_type="text", text="first question", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_q2",
                        msg_type="text", text="second question", create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])
      self._n = 0

    def push_back(self, message):
      self._messages.insert(0, message)

    async def receive(self, timeout=300):
      self._n += 1
      if self._n == 2:
        await asyncio.sleep(0.05)
      if self._n == 3:
        await turn_done.wait()
      return await super().receive(timeout)

    async def send_card(self, _chat_id, card):
      cards_sent.append(card)
      return "om_card"

    async def update_card(self, card_id, card):
      cards_sent.append(card)
      return card_id

  channel = _SteerChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_SteeringAgent()), \
       mock.patch("nemo.agent._done_body_segments", return_value=None), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  done = [c for c in cards_sent if cards.is_done_card(c)]
  body = done[-1]["body"]["elements"]
  contents = [e.get("content", "") for e in body if e.get("tag") == "markdown"]
  assert "answering the second question" in contents
  assert "answering the first question" not in contents, \
    "control: without the snapshot the first answer is missing from the body"


@pytest.mark.parametrize("command, need_mention", [
  ("/queue", False), ("/queue", True), ("/esc", True),
])
def test_explicit_follow_up_during_turn_bypasses_steering(tmp_path, command, need_mention):
  """An explicit follow-up runs in its own turn, including in mention mode."""
  prompts: list[str] = []
  steered: list[str] = []
  interrupted: list[str] = []
  finish_first_turn = asyncio.Event()
  turn2_done = asyncio.Event()

  class _SteeringAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steered.append(text)
      return True

    async def interrupt(self):
      interrupted.append(prompts[-1])
      finish_first_turn.set()

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      if len(prompts) == 1:
        await asyncio.to_thread(lambda: on_event(
          ProgressEvent(kind="tool", summary="Read", first=True)))
        await finish_first_turn.wait()
      else:
        await asyncio.to_thread(lambda: on_event(AnswerEvent("queued done")))
        turn2_done.set()
      await asyncio.to_thread(lambda: on_event(
        DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  class _QueueChannel(_QueuedChannel):
    def __init__(self):
      work = _command_message("work on it", "om_work")
      if need_mention:
        work.text = "@_user_1 work on it"
        work.mentions = [{"key": "@_user_1", "id": "ou_bot"}]
      follow_up = _command_message(
        f"{command} handle this later\n\n(The user is replying to this earlier message: hello)",
        "om_follow_up",
      )
      super().__init__("oc_test", [
        work,
        follow_up,
        _command_message("/exit", "om_exit"),
      ])

    def push_back(self, message):
      self._messages.insert(0, message)

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.message_id == "om_follow_up" and not nxt.is_command_follow_up:
        await asyncio.sleep(0.05)
      if nxt is not None and nxt.text == "/exit":
        await turn2_done.wait()
      return await super().receive(timeout)

    async def add_reaction(self, message_id, emoji_type):
      if command == "/queue" and message_id == "om_follow_up" and emoji_type == "OneSecond":
        finish_first_turn.set()
      return "r_" + emoji_type.lower()

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _QueueChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_SteeringAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={"need_mention": need_mention}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(asyncio.wait_for(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-6"), timeout=5))

  assert result == 0
  assert steered == []
  assert ("work on it" in interrupted) == (command == "/esc")
  assert prompts == ["work on it", "handle this later"]


def test_stranded_steer_is_requeued(tmp_path):
  """If `steer()` accepted a follow-up but the turn never actually folded it
  in (end-of-turn / reconnect race), the optimistic `Get` is reverted and the
  message is re-queued so the NEXT turn processes it — never silently lost."""
  prompts: list[str] = []
  steer_seen = asyncio.Event()
  turn1_done = asyncio.Event()
  turn2_done = asyncio.Event()

  class _DroppingAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steer_seen.set()
      return True  # accepted by client.query()...

    def unconsumed_steers(self, texts):
      return list(texts)  # ...but the turn never consumed it

    def trailing_note(self, _sdk_session_id):
      return ""

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      if len(prompts) == 1:
        await asyncio.to_thread(lambda: on_event(
          ProgressEvent(kind="tool", summary="Read", first=True)))
        await steer_seen.wait()
        await asyncio.to_thread(lambda: on_event(
          DoneEvent(cost=0.0, usage={"input_tokens": 1})))
        turn1_done.set()
      else:
        await asyncio.to_thread(lambda: on_event(AnswerEvent("done")))
        await asyncio.to_thread(lambda: on_event(
          DoneEvent(cost=0.0, usage={"input_tokens": 1})))
        turn2_done.set()
      return 0.0, {"input_tokens": 1}

  class _DropChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_steer",
                        msg_type="text", text="also handle the edge case",
                        create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])
      self._n = 0

    def push_back(self, message):
      self._messages.insert(0, message)  # re-queued steer comes back here

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.text == "also handle the edge case" \
          and not steer_seen.is_set():
        await asyncio.sleep(0.05)  # let turn 1 establish before steering
      if nxt is not None and nxt.text == "/exit":
        await turn2_done.wait()  # hold /exit until the re-queued turn ran
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _DropChannel()
  remove_reaction = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_DroppingAgent()), \
       mock.patch.object(_FakeChannel, "remove_reaction", remove_reaction), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # The stranded steer was re-queued: its text drove a SECOND turn.
  assert len(prompts) == 2
  assert "also handle the edge case" in prompts[1]
  # And its optimistic Get was reverted.
  assert ("om_steer", "r_thinking") in [
    c.args for c in remove_reaction.await_args_list]


def test_text_only_turn_defers_followup_to_next_turn(tmp_path):
  """Boundary-deferred steering: a follow-up sent while the turn is still a
  TEXT-only answer (no tool-call boundary reached) must NOT be steered into it —
  folding it onto the running turn is what made replies land on the previous
  question's card. It is held, and because the turn ends before any tool
  boundary, it runs as its OWN next turn."""
  prompts: list[str] = []
  steered: list[str] = []
  deferred_acked = asyncio.Event()
  turn1_done = asyncio.Event()
  turn2_done = asyncio.Event()

  class _TextOnlyAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steered.append(text)
      return True

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      if len(prompts) == 1:
        # Text-only: emit an answer, NEVER a tool ProgressEvent. The follow-up
        # arrives during this window and must be deferred, not steered.
        await asyncio.to_thread(lambda: on_event(AnswerEvent("first answer")))
        await deferred_acked.wait()
        await asyncio.to_thread(lambda: on_event(
          DoneEvent(cost=0.0, usage={"input_tokens": 1})))
        turn1_done.set()
      else:
        await asyncio.to_thread(lambda: on_event(AnswerEvent("second answer")))
        await asyncio.to_thread(lambda: on_event(
          DoneEvent(cost=0.0, usage={"input_tokens": 1})))
        turn2_done.set()
      return 0.0, {"input_tokens": 1}

  class _TextChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_follow",
                        msg_type="text", text="also handle the edge case",
                        create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])

    def push_back(self, message):
      self._messages.insert(0, message)  # deferred follow-up comes back here

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.text == "also handle the edge case" \
          and not deferred_acked.is_set():
        await asyncio.sleep(0.05)  # let turn 1 establish before the follow-up
      if nxt is not None and nxt.text == "/exit":
        await turn2_done.wait()  # hold /exit until the deferred turn ran
      return await super().receive(timeout)

    async def add_reaction(self, message_id, emoji_type):
      if message_id == "om_follow" and emoji_type == "OneSecond":
        deferred_acked.set()  # follow-up received & deferred (pending ack)
      return "r_" + emoji_type.lower()

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _TextChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_TextOnlyAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # Never folded into the text-only turn ...
  assert steered == []
  # ... it ran as its own next turn instead.
  assert len(prompts) == 2
  assert prompts[0] == "work on it"
  assert "also handle the edge case" in prompts[1]


def test_deferred_followup_folds_at_tool_boundary(tmp_path):
  """A follow-up deferred during the text phase IS steered in once the turn
  reaches a tool-call boundary — genuine mid-task course-correction. It folds
  into the SAME turn (no second turn)."""
  prompts: list[str] = []
  steered: list[str] = []
  deferred_acked = asyncio.Event()
  steer_seen = asyncio.Event()
  turn1_done = asyncio.Event()

  class _BoundaryAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steered.append(text)
      steer_seen.set()
      return True

    def unconsumed_steers(self, texts):
      return []  # the turn folded it in

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      # Text phase first (no tool) so the follow-up is DEFERRED, not steered.
      await asyncio.to_thread(lambda: on_event(AnswerEvent("thinking...")))
      await deferred_acked.wait()
      # Now cross a tool-call boundary — _watch_signals folds the deferred
      # follow-up in as a steer.
      await asyncio.to_thread(lambda: on_event(
        ProgressEvent(kind="tool", summary="Read", first=True)))
      await steer_seen.wait()
      await asyncio.to_thread(lambda: on_event(
        DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      turn1_done.set()
      return 0.0, {"input_tokens": 1}

  class _BoundaryChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_follow",
                        msg_type="text", text="also handle the edge case",
                        create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])

    def push_back(self, message):
      self._messages.insert(0, message)

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.text == "also handle the edge case" \
          and not deferred_acked.is_set():
        await asyncio.sleep(0.05)  # let turn 1 establish before the follow-up
      if nxt is not None and nxt.text == "/exit":
        # Do NOT block forever: _watch_signals must keep re-polling so the
        # boundary flush runs. Yield None until the turn is truly done.
        try:
          await asyncio.wait_for(turn1_done.wait(), timeout=0.05)
        except asyncio.TimeoutError:
          return None
      return await super().receive(timeout)

    async def add_reaction(self, message_id, emoji_type):
      if message_id == "om_follow" and emoji_type == "OneSecond":
        deferred_acked.set()
      return "r_" + emoji_type.lower()

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _BoundaryChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_BoundaryAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # Folded into the running turn at the boundary ...
  assert steered == ["also handle the edge case"]
  # ... and did NOT spawn a second turn.
  assert prompts == ["work on it"]


def test_stranded_steer_after_stop_is_not_requeued(tmp_path):
  """When the user presses Stop, a steer the interrupted turn never folded in
  must NOT be re-queued — halt means halt. Re-queuing would immediately spawn a
  fresh turn, making Stop feel broken (every Stop bounced into a new turn). The
  optimistic Get is still reverted so no checkmark implies work that didn't
  happen."""
  prompts: list[str] = []
  steer_seen = asyncio.Event()
  interrupted = asyncio.Event()

  class _StopAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steer_seen.set()
      return True  # accepted by client.query()...

    def unconsumed_steers(self, texts):
      return list(texts)  # ...but the interrupted turn never consumed it

    def trailing_note(self, _sdk_session_id):
      return ""

    async def interrupt(self):
      interrupted.set()  # unblock run_turn so it winds down after Stop

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      await asyncio.to_thread(lambda: on_event(
        ProgressEvent(kind="tool", summary="Read", first=True)))
      await steer_seen.wait()
      await interrupted.wait()  # hold the turn open until Stop interrupts it
      await asyncio.to_thread(lambda: on_event(
        DoneEvent(cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  class _StopChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_steer",
                        msg_type="text", text="also handle the edge case",
                        create_time="2"),
        IncomingMessage(event_type="card.action.trigger", chat_id="oc_test",
                        operator_id="ou_user", sender_id="ou_user",
                        message_id="om_stop", action_value={"action": "stop"},
                        create_time="3"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="4"),
      ])

    def push_back(self, message):
      self._messages.insert(0, message)

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.text == "also handle the edge case" \
          and not steer_seen.is_set():
        await asyncio.sleep(0.05)  # let turn 1 establish before steering
      return await super().receive(timeout)

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _StopChannel()
  remove_reaction = mock.AsyncMock()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_StopAgent()), \
       mock.patch.object(_FakeChannel, "remove_reaction", remove_reaction), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # Only the first turn ran — the stranded steer was DROPPED, not replayed.
  assert len(prompts) == 1
  # But its optimistic Get was still reverted.
  assert ("om_steer", "r_thinking") in [
    c.args for c in remove_reaction.await_args_list]


def test_early_esc_before_first_token_still_shows_stopped_card(tmp_path):
  """If Stop lands before the first assistant token, no working card exists yet
  (_turn_card_id is None). The interrupt path must still CREATE a "Stopped" card
  instead of a silent no-op, so the user sees that the esc landed. Without the
  fix _update_interrupt_card early-returns and zero cards are sent."""
  interrupted = asyncio.Event()
  sent_cards: list = []
  updated_cards: list = []

  class _SilentTurnAgent(_FakeAgent):
    async def interrupt(self):
      interrupted.set()  # unblock run_turn so it winds down after Stop

    async def run_turn(self, _prompt, _on_event):
      # Emit NOTHING before the interrupt — no ProgressEvent/AnswerEvent, so
      # the working card is never created and _turn_card_id stays None.
      await interrupted.wait()
      return 0.0, {"input_tokens": 1}

  class _EarlyStopChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_work",
                        msg_type="text", text="work on it", create_time="1"),
        IncomingMessage(event_type="card.action.trigger", chat_id="oc_test",
                        operator_id="ou_user", sender_id="ou_user",
                        message_id="om_stop", action_value={"action": "stop"},
                        create_time="2"),
        IncomingMessage(event_type="im.message.receive_v1", chat_id="oc_test",
                        sender_id="ou_user", message_id="om_exit",
                        msg_type="text", text="/exit", create_time="3"),
      ])

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.event_type == "card.action.trigger":
        await asyncio.sleep(0.05)  # let the turn establish before stopping
      return await super().receive(timeout)

    async def send_card(self, _chat_id, card):
      sent_cards.append(card)
      return "om_stopped_card"

    async def update_card(self, card_id, card):
      updated_cards.append(card)
      return card_id

  channel = _EarlyStopChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_SilentTurnAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # The fix CREATES an interrupt card even with no working card (without it,
  # _update_interrupt_card early-returns and this "Stopping..." card is absent).
  sent_titles = [
    c.get("header", {}).get("title", {}).get("content") for c in sent_cards]
  assert "Stopping..." in sent_titles
  # ...and the same card is then transitioned to the final "Stopped" state.
  updated_titles = [
    c.get("header", {}).get("title", {}).get("content") for c in updated_cards]
  assert "Stopped" in updated_titles


def test_pacing_hint_prepended_after_timeout(tmp_path):
  """After a TimeoutError the next turn's prompt is prefixed with a pacing hint;
  the hint is not applied to subsequent turns."""
  from nemo.channel import IncomingMessage

  class _TimeoutThenOkAgent(_FakeAgent):
    def __init__(self):
      self.prompts: list[str] = []
      self._calls = 0

    async def run_turn(self, prompt, on_event):
      self.prompts.append(prompt)
      self._calls += 1
      if self._calls == 1:
        raise TimeoutError("simulated SDK heartbeat timeout")
      def _emit():
        on_event(AnswerEvent("ok"))
        on_event(DoneEvent(cost=0.0, usage={}))
      await asyncio.to_thread(_emit)
      return 0.0, {}

  class _PushBackChannel(_QueuedChannel):
    """_QueuedChannel that actually re-inserts pushed-back messages so the
    timeout requeue path is observable in tests."""
    def push_back(self, message):
      self._messages.insert(0, message)

  msg_user = lambda mid, text, ts: IncomingMessage(
    event_type="im.message.receive_v1", chat_id="oc_test",
    sender_id="ou_user", message_id=mid, msg_type="text",
    text=text, create_time=ts,
  )

  agent = _TimeoutThenOkAgent()
  # /clear between turns 2 and 3 ensures /exit is consumed at top-of-loop
  # rather than caught mid-turn by the signal watcher.
  queued = _PushBackChannel("oc_test", [
    msg_user("om1", "do the big task", "1"),
    msg_user("om2", "continue", "2"),
    msg_user("om3", "and then this", "3"),
    msg_user("om_exit", "/exit", "4"),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # We only assert that the second turn (post-timeout) has the hint and the
  # first turn does not. Whether a third user turn lands before /exit's signal
  # depends on watcher scheduling, which is out of scope for this test.
  assert len(agent.prompts) >= 2
  assert agent.prompts[0] == "do the big task"
  assert agent.prompts[1].startswith("[Nemo 系统提示]")
  assert "continue" in agent.prompts[1]
  # Any later prompt must not carry the hint — one-shot semantics.
  for later in agent.prompts[2:]:
    assert not later.startswith("[Nemo 系统提示]"), later


def test_recall_turn_shows_placeholder_card_before_first_token(tmp_path):
  """A recall turn surfaces a working card with a blue status banner up
  front, before the SDK streams its first token, so the (often long)
  resume + transcript-read silence is explained instead of leaving the
  user on the recall ack. The banner clears once real progress streams."""
  import json

  banner_marker = "Reading the recalled session transcript"

  class _RecallChannel(_QueuedChannel):
    def __init__(self, chat_id, messages):
      super().__init__(chat_id, messages)
      self.sent_cards: list[object] = []
      self.updated_cards: list[object] = []

    async def send_card(self, _chat_id, card):
      self.sent_cards.append(card)
      return "om_card"

    async def update_card(self, card_id, card):
      self.updated_cards.append(card)
      return card_id

  class _RecallAgent(_FakeAgent):
    def __init__(self):
      self.sent_at_entry: int | None = None

    def trailing_note(self, _sdk_session_id):
      return ""

    async def run_turn(self, _prompt, on_event):
      # Snapshot what the user can already see at the instant the SDK turn
      # begins — i.e. before any progress streams. The placeholder must be
      # among these.
      self.sent_at_entry = len(channel.sent_cards)

      def _emit():
        # First real progress only after the (here-simulated) wait.
        on_event(ProgressEvent(kind="tool", summary="Read: past.jsonl", first=True))
        on_event(AnswerEvent("Recovered: was fixing the parser."))
        on_event(DoneEvent(cost=0.0, usage={}))
      await asyncio.to_thread(_emit)
      return 0.0, {}

  agent = _RecallAgent()
  channel = _RecallChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="", message_id="recall_abc_1", msg_type="text",
      text=_RECALL_PROMPT_PREFIX + "The user asked you to recall a past "
      "coding session in this project.", create_time="1", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  # The placeholder card was visible BEFORE the SDK produced any event.
  assert agent.sent_at_entry is not None and agent.sent_at_entry >= 1
  pre_turn = channel.sent_cards[:agent.sent_at_entry]
  assert any(
    banner_marker in json.dumps(c, ensure_ascii=False) for c in pre_turn), pre_turn
  # Banner uses the blue informational colour.
  placeholder = next(
    c for c in pre_turn if banner_marker in json.dumps(c, ensure_ascii=False))
  assert "blue" in json.dumps(placeholder, ensure_ascii=False)
  # Once real progress streamed, the banner is gone from every later update
  # (working refresh + done card) — it doesn't linger as stale.
  for card in channel.updated_cards:
    assert banner_marker not in json.dumps(card, ensure_ascii=False), card


def test_shell_bang_context_injected_next_turn_double_bang_not_injected(tmp_path):
  from nemo.channel import IncomingMessage

  class _CapturingAgent(_FakeAgent):
    def __init__(self):
      self.prompts: list[str] = []

    def trailing_note(self, _sdk_session_id):
      return ""

    async def run_turn(self, prompt, on_event):
      self.prompts.append(prompt)
      def _emit():
        on_event(AnswerEvent("ok"))
        on_event(DoneEvent(cost=0.0, usage={}))
      await asyncio.to_thread(_emit)
      return 0.0, {}

  class _FakeShellManager:
    def __init__(self, _channel, *, chat_id, project_dir, on_context, timeout=60.0):
      del chat_id, project_dir, timeout
      self._on_context = on_context
      self.started: list[tuple[str, bool]] = []

    async def start(self, shortcut):
      self.started.append((shortcut.command, shortcut.inject_context))
      if shortcut.inject_context:
        self._on_context(
          "[Nemo shell context]\n"
          f"Command:\n{shortcut.command}\n\n"
          "Output:\ninjected-output")
      return "started"

    async def abort(self, _job_id):
      return True

    async def close(self):
      pass

    def set_project_dir(self, _project_dir):
      pass

  msg_user = lambda mid, text, ts: IncomingMessage(
    event_type="im.message.receive_v1", chat_id="oc_test",
    sender_id="ou_user", message_id=mid, msg_type="text",
    text=text, create_time=ts,
  )

  agent = _CapturingAgent()
  channel = _QueuedChannel("oc_test", [
    msg_user("om_shell1", "!echo injected-output", "1"),
    msg_user("om_shell2", "!!echo hidden-output", "2"),
    msg_user("om_prompt", "what happened?", "3"),
    msg_user("om_exit", "/exit", "4"),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent.shell_command.ShellJobManager", _FakeShellManager), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  assert agent.prompts
  assert "[Nemo shell context]" in agent.prompts[0]
  assert "echo injected-output" in agent.prompts[0]
  assert "injected-output" in agent.prompts[0]
  assert "hidden-output" not in agent.prompts[0]
  assert agent.prompts[0].endswith("[User message]\nwhat happened?")


def test_shell_complex_command_e2e_injects_real_subprocess_result(tmp_path):
  from nemo.channel import IncomingMessage

  class _CapturingAgent(_FakeAgent):
    def __init__(self):
      self.prompts: list[str] = []

    def trailing_note(self, _sdk_session_id):
      return ""

    async def run_turn(self, prompt, on_event):
      self.prompts.append(prompt)
      def _emit():
        on_event(AnswerEvent("ok"))
        on_event(DoneEvent(cost=0.0, usage={}))
      await asyncio.to_thread(_emit)
      return 0.0, {}

  class _ShellE2EChannel(_FakeChannel):
    def __init__(self, _chat_id, queued):
      super().__init__(_chat_id)
      self._messages = list(queued)
      self.sent_cards: list[object] = []
      self.updated_cards: list[object] = []
      self._shell_done = asyncio.Event()
      self._card_count = 0

    async def receive(self, timeout=300):
      if not self._messages:
        return None
      # Do not let the in-turn watcher consume /exit; leave it for the
      # top-level loop after the agent turn completes.
      if self._messages[0].text == "/exit" and timeout < 100:
        await asyncio.sleep(0.01)
        return None
      # Hold the user's follow-up until the real shell job has completed
      # and queued its context.
      if self._messages[0].text == "summarize shell result":
        try:
          await asyncio.wait_for(self._shell_done.wait(), timeout=5)
        except TimeoutError:
          pass
      return self._messages.pop(0)

    async def send_card(self, chat_id, card):
      self.sent_cards.append(card)
      self._card_count += 1
      return f"om_card_{self._card_count}"

    async def update_card(self, card_id, card):
      self.updated_cards.append(card)
      title = card.get("header", {}).get("title", {}).get("content", "")
      if title.startswith("Shell ") and title != "Shell running":
        self._shell_done.set()
      return card_id

    def push_back(self, message):
      self._messages.insert(0, message)

  msg_user = lambda mid, text, ts: IncomingMessage(
    event_type="im.message.receive_v1", chat_id="oc_test",
    sender_id="ou_user", message_id=mid, msg_type="text",
    text=text, create_time=ts,
  )
  marker = "nemo-shell-e2e-marker"
  out_path = tmp_path / "shell-e2e.txt"
  code = (
    "import json, pathlib, sys, time\n"
    f"path = pathlib.Path({str(out_path)!r})\n"
    "path.write_text('file-content', encoding='utf-8')\n"
    "print('phase=begin', flush=True)\n"
    "time.sleep(0.2)\n"
    f"print(json.dumps({{'marker': {marker!r}, 'numbers': [1, 2, 3]}}), flush=True)\n"
    "print('warn=stderr-line', file=sys.stderr, flush=True)\n"
    "print('phase=end', flush=True)\n"
  )
  command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
  channel = _ShellE2EChannel("oc_test", [
    msg_user("om_shell", f"!{command}", "1"),
    msg_user("om_prompt", "summarize shell result", "2"),
    msg_user("om_exit", "/exit", "3"),
  ])
  agent = _CapturingAgent()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  rendered_cards = "\n".join(str(card) for card in channel.updated_cards)
  assert out_path.exists(), rendered_cards
  assert out_path.read_text(encoding="utf-8") == "file-content", rendered_cards
  assert agent.prompts
  prompt = agent.prompts[0]
  assert "[Nemo shell context]" in prompt
  assert marker in prompt
  assert "phase=begin" in prompt
  assert "phase=end" in prompt
  assert "warn=stderr-line" in prompt
  assert prompt.endswith("[User message]\nsummarize shell result")
  assert any(
    card.get("header", {}).get("title", {}).get("content") == "Shell done"
    for card in channel.updated_cards
  )


def test_main_loop_saves_the_agent_session_and_only_displays_usage(tmp_path):
  """Per-agent session storage requires the daemon's --agent to
  reach both db.get_sdk_session_id (resume lookup at startup) and
  db.set_sdk_session_id (write back from DoneEvent.session_id). A
  typo or a missed kwarg silently degrades back to the old
  agent-blind behavior."""
  from nemo.channel import IncomingMessage

  recorded_get: list[tuple[str, str, str]] = []
  recorded_set: list[tuple[str, str, str, str]] = []

  class _SpyDB(_FakeDB):
    def get_chat_owner(self, _chat_id):
      # Return non-None so main_loop bothers calling get_sdk_session_id —
      # otherwise the early-out would skip the lookup entirely.
      return "old_session"

    def get_sdk_session_id(self, chat_id, agent, endpoint_key=""):
      recorded_get.append((chat_id, agent, endpoint_key))
      return ""

    def set_sdk_session_id(self, chat_id, sdk_session_id, agent,
                           endpoint_key=""):
      recorded_set.append((chat_id, sdk_session_id, agent, endpoint_key))

  class _SessionEmittingAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read a.py"))
        on_event(AnswerEvent("ok"))
        # Non-empty session_id is what triggers set_sdk_session_id.
        on_event(DoneEvent(cost=0.01, usage={"input_tokens": 1},
                           session_id="codex-thread-xyz"))
      await asyncio.to_thread(_emit)
      return 0.01, {"input_tokens": 1}

  class _TurnChannel(_QueuedChannel):
    async def update_card(self, card_id, card):
      self.cards.append(card)
      return card_id

  agent = _SessionEmittingAgent()
  queued = _TurnChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="hello", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _SpyDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "gpt-5.5", agent="codex")
    )
  assert rc == 0

  # Read path: agent is correctly threaded into get_sdk_session_id.
  # Default endpoint at startup → endpoint_key="".
  assert recorded_get == [("oc_test", "codex", "")], recorded_get
  # Write path: DoneEvent.session_id reaches the codex column, not a
  # agent-blind one. Default endpoint stays under endpoint_key="".
  assert ("oc_test", "codex-thread-xyz", "codex", "") in recorded_set, recorded_set
  done = next(card for card in queued.cards if cards.is_done_card(card))
  assert done["body"]["elements"][-1]["content"] == (
    "<font color='grey'>i 1 · cr 0 · o 0</font>")


_PRE_CLEAR_SESSION = "0cacc878-12e4-4c46-bdfe-0d5c76f97fd4"


class _ClearTrackingDB(_FakeDB):
  """DB double that models the persisted resume slot as live state."""

  def __init__(self, _project_dir):
    super().__init__(_project_dir)
    self.stored = _PRE_CLEAR_SESSION
    self.writes: list[str] = []

  def get_chat_owner(self, _chat_id):
    return "old_session"

  def get_sdk_session_id(self, _chat_id, _agent, _endpoint_key=""):
    return self.stored

  def set_sdk_session_id(self, _chat_id, sdk_session_id, _agent,
                         _endpoint_key=""):
    self.stored = sdk_session_id
    self.writes.append(sdk_session_id)


def _run_clear_then_exit(tmp_path, db) -> None:
  """Drive main_loop through `/clear` and then `/exit`."""
  from nemo.channel import IncomingMessage

  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_clear", msg_type="text",
      text="/clear", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", return_value=db), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))
  assert rc == 0


def test_clear_persists_an_empty_resume_id_immediately(tmp_path):
  """`/clear` must drop the PERSISTED resume id, not just the live client.

  The id is otherwise rewritten only when a turn completes, so a `/restart`
  (or crash) between the clear and the next turn made the next daemon
  resume the cleared session and append the new conversation to the old
  transcript (2026-12-07, oc_623b670a…: /clear at 13:35:15, /restart at
  13:35:19, and the reimbursement work landed in the pre-clear session,
  whose recall preview still showed the session's unrelated first prompt).
  """
  db = _ClearTrackingDB(str(tmp_path))
  _run_clear_then_exit(tmp_path, db)
  assert db.stored == "", db.writes
  assert db.writes == [""], db.writes


def test_control_clear_without_immediate_persistence_keeps_the_old_resume_id(
  tmp_path,
):
  """Control: with the write-through patched out, the DB keeps the pre-clear
  id — exactly the state the next daemon start resumes. This pins that the
  test above is the persistence, not some other incidental write."""
  db = _ClearTrackingDB(str(tmp_path))
  with mock.patch.object(
    nemo.agent, "_persist_cleared_session", lambda *a, **k: None,
  ):
    _run_clear_then_exit(tmp_path, db)
  assert db.stored == _PRE_CLEAR_SESSION


def test_compact_failure_preserves_codex_resume_slot(tmp_path):
  """Compaction failure should not silently discard memory. The daemon reports
  the failure and keeps the active Codex thread as the next resume target.
  """
  from nemo.channel import IncomingMessage

  recorded_set: list[tuple[str, str, str, str]] = []

  class _ResumeDB(_FakeDB):
    def get_chat_owner(self, _chat_id):
      return "old_session"

    def get_sdk_session_id(self, _chat_id, _agent, _endpoint_key=""):
      return "codex-thread-big"

    def set_sdk_session_id(self, chat_id, sdk_session_id, agent,
                           endpoint_key=""):
      recorded_set.append((chat_id, sdk_session_id, agent, endpoint_key))

  class _FailingCompactAgent(_FakeAgent):
    def __init__(self):
      self.start_resumes: list[str] = []
      self.reset_resumes: list[str] = []

    async def start(self, _project_dir, _model, resume=""):
      self.start_resumes.append(resume)

    async def reset(self, _project_dir, _model, resume=""):
      self.reset_resumes.append(resume)

    async def run_turn(self, _prompt, _on_event):
      raise RuntimeError(
        "Error running remote compact task: stream disconnected before "
        "completion: error sending request for url "
        "(https://chatgpt.com/backend-api/codex/responses)"
      )

  agent = _FailingCompactAgent()
  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="continue", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _ResumeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "gpt-5.5", agent="codex")
    )

  assert rc == 0
  assert agent.start_resumes == ["codex-thread-big"]
  assert agent.reset_resumes == []
  assert ("oc_test", "", "codex", "") not in recorded_set


def test_model_switch_to_preset_sets_endpoint_and_remote_name(tmp_path):
  """`/model deepseek-v4-pro` must (a) flip the agent's EndpointConfig
  to the preset's anthropic_url + api key, (b) feed the protocol-
  specific remote name (e.g. ``deepseek-v4-pro[1m]``) into the next
  reset(), and (c) NOT crash on the legacy is_model_compatible path."""
  import os as _os
  from nemo.channel import IncomingMessage

  endpoint_history: list[tuple[str, str]] = []  # (base_url, api_key)
  reset_history: list[str] = []                  # model passed to reset

  class _SpyAgent(_FakeAgent):
    def set_endpoint(self, endpoint):
      endpoint_history.append((endpoint.base_url, endpoint.api_key))

    async def reset(self, _project_dir, model, resume=""):
      del resume
      reset_history.append(model)

  agent = _SpyAgent()
  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_switch", msg_type="text",
      # Internal = the picker's Submit route: a user-typed `/model <text>`
      # is a filter, so a real selection arrives synthesised like this.
      text="/model deepseek-v4-pro", create_time="1", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch.dict(_os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
       mock.patch("nemo.agent.load_credentials", return_value={
         "app_id": "a", "app_secret": "s", "email": "u@e.com",
       }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude")
    )
  assert rc == 0
  # Endpoint gets flipped exactly once with the DeepSeek anthropic URL
  # + key from the env var.
  assert endpoint_history == [
    ("https://api.deepseek.com/anthropic", "sk-test"),
  ], endpoint_history
  # Reset is called with the protocol-specific remote name (the [1m]
  # variant for the Anthropic side).
  assert "deepseek-v4-pro[1m]" in reset_history, reset_history


def test_model_switch_isolates_session_per_endpoint(tmp_path):
  """Regression: `/model deepseek-v4-pro` then `/model claude-opus-4-7`
  must NOT feed the DeepSeek session id back into real Anthropic.

  The DeepSeek Anthropic-compat gateway emits ``thinking`` blocks whose
  signatures only verify at DeepSeek; replaying that transcript against
  api.anthropic.com yields ``400 Invalid signature in thinking block``
  and wedges the session. Each upstream endpoint must keep its own
  resume id.
  """
  import os as _os
  from nemo.channel import IncomingMessage

  reset_calls: list[tuple[str, str, str]] = []  # (model, resume, endpoint_url)

  class _SpyAgent(_FakeAgent):
    def __init__(self):
      super().__init__()
      self._endpoint_url = ""

    def set_endpoint(self, endpoint):
      self._endpoint_url = endpoint.base_url

    async def reset(self, _project_dir, model, resume=""):
      reset_calls.append((model, resume, self._endpoint_url))

  agent = _SpyAgent()

  class _SpyDB(_FakeDB):
    """Default endpoint has a stored session from previous turns; the
    DeepSeek preset slot is empty. After switching to DeepSeek and back,
    the daemon should restore the default-endpoint session — NOT
    whatever DeepSeek left behind."""

    def __init__(self, project_dir):
      super().__init__(project_dir)
      # Persisted store: {(chat, agent, endpoint_key): sdk_session_id}
      self._store: dict[tuple[str, str, str], str] = {
        ("oc_test", "claude", ""): "default-uuid",
      }

    def get_sdk_session_id(self, chat_id, agent, endpoint_key=""):
      return self._store.get((chat_id, agent, endpoint_key), "")

    def set_sdk_session_id(self, chat_id, sdk_session_id, agent,
                           endpoint_key=""):
      self._store[(chat_id, agent, endpoint_key)] = sdk_session_id

  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_to_deepseek", msg_type="text",
      text="/model deepseek-v4-pro", create_time="1", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_back_to_opus", msg_type="text",
      text="/model claude-opus-4-7", create_time="2", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="3",
    ),
  ])

  with mock.patch.dict(_os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
       mock.patch("nemo.agent.load_credentials", return_value={
         "app_id": "a", "app_secret": "s", "email": "u@e.com",
       }), \
       mock.patch("nemo.agent.Database", _SpyDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude")
    )
  assert rc == 0

  # Two reset() calls: one for each /model switch.
  assert len(reset_calls) == 2, reset_calls
  # First switch: opus default → DeepSeek preset. DeepSeek slot is empty
  # in this DB, so the daemon must start a fresh session (resume=""),
  # not replay the default-endpoint transcript against DeepSeek.
  model1, resume1, endpoint1 = reset_calls[0]
  assert model1 == "deepseek-v4-pro[1m]", reset_calls
  assert resume1 == "", reset_calls
  assert endpoint1 == "https://api.deepseek.com/anthropic", reset_calls
  # Second switch: DeepSeek preset → opus default. THIS is the bug
  # path. Resume MUST come from the default-endpoint slot
  # ("default-uuid"), not from the DeepSeek session (whatever the
  # daemon ended up holding while running against the gateway).
  model2, resume2, endpoint2 = reset_calls[1]
  assert model2 == "claude-opus-4-7", reset_calls
  assert resume2 == "default-uuid", reset_calls
  assert endpoint2 == "", reset_calls


def test_model_swap_within_same_endpoint_keeps_session(tmp_path):
  """Swapping between two models that share an upstream (e.g.
  opus↔sonnet, both on api.anthropic.com) must keep the same SDK
  session. The bug fix isolates by endpoint URL, not by model name —
  routine model swaps should NOT segment context."""
  from nemo.channel import IncomingMessage

  reset_calls: list[tuple[str, str]] = []  # (model, resume)

  class _SpyAgent(_FakeAgent):
    def set_endpoint(self, _endpoint):
      pass

    async def reset(self, _project_dir, model, resume=""):
      reset_calls.append((model, resume))

  agent = _SpyAgent()

  class _SpyDB(_FakeDB):
    def __init__(self, project_dir):
      super().__init__(project_dir)
      self._store: dict[tuple[str, str, str], str] = {
        ("oc_test", "claude", ""): "default-uuid",
      }

    def get_sdk_session_id(self, chat_id, agent, endpoint_key=""):
      return self._store.get((chat_id, agent, endpoint_key), "")

    def set_sdk_session_id(self, chat_id, sdk_session_id, agent,
                           endpoint_key=""):
      self._store[(chat_id, agent, endpoint_key)] = sdk_session_id

  queued = _QueuedChannel("oc_test", [
    # Start on claude-opus-4-7 (default endpoint). Switch to sonnet,
    # then haiku — both also on default endpoint. Session continuity
    # is what we're checking.
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_to_sonnet", msg_type="text",
      text="/model claude-sonnet-4-6", create_time="1", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_to_haiku", msg_type="text",
      text="/model claude-haiku-4-5", create_time="2", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="3",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
         "app_id": "a", "app_secret": "s", "email": "u@e.com",
       }), \
       mock.patch("nemo.agent.Database", _SpyDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude")
    )
  assert rc == 0

  # Both switches stay on the default endpoint and so must resume the
  # same session id. Losing continuity here would break the user-
  # facing promise that "swap model = pick a different brain for the
  # same conversation".
  assert len(reset_calls) == 2, reset_calls
  for model, resume in reset_calls:
    assert resume == "default-uuid", (model, resume, reset_calls)
  assert reset_calls[0][0] == "claude-sonnet-4-6", reset_calls
  assert reset_calls[1][0] == "claude-haiku-4-5", reset_calls


def _mock_doubao_chat(monkeypatch, channel, factory, db_type):
  monkeypatch.setattr("nemo.agent.load_credentials", lambda: {
    "app_id": "a", "app_secret": "s", "email": "u@e.com",
  })
  monkeypatch.setattr("nemo.agent.Database", db_type)
  monkeypatch.setattr("nemo.agent.LarkChannel", lambda *_a, **_kw: channel)
  monkeypatch.setattr("nemo.agent.build_coding_agent", factory)
  monkeypatch.setattr("nemo.group_config.load_config", lambda *_a: {})
  monkeypatch.setattr("nemo.config.load_relay_config", lambda: ("", ""))
  monkeypatch.setattr("signal.signal", lambda *_a: None)


def _try_failing_doubao_switch(tmp_path, monkeypatch, *, permission="acceptEdits"):
  from nemo.doubao_agent import DoubaoCodingAgent

  current = _FakeAgent()
  current.stop = mock.AsyncMock()
  channel = _QueuedChannel("oc_test", [
    _command_message("/agent doubao", "om_switch"),
    _command_message("/exit", "om_exit"),
  ])
  monkeypatch.setattr("nemo.doubao_agent.doubao_executable", lambda: "/test/doubao")
  monkeypatch.setattr("nemo.doubao_agent.doubao_models", lambda _project: ())
  send = mock.AsyncMock()
  monkeypatch.setattr("nemo.agent._send_response", send)

  def factory(kind, *_args, permission_mode, **_kwargs):
    if kind == "doubao":
      return DoubaoCodingAgent(permission_mode=permission_mode)
    return current

  _mock_doubao_chat(monkeypatch, channel, factory, _FakeDB)
  assert asyncio.run(main_loop(
    "oc_test", str(tmp_path), "claude-opus-4-7", permission_mode=permission,
  )) == 0
  assert any(
    "Current agent: **claude**" in call.args[2] for call in send.await_args_list
  )
  return current.stop.await_count


def test_failed_doubao_switch_keeps_the_running_agent(tmp_path, monkeypatch):
  assert _try_failing_doubao_switch(tmp_path, monkeypatch) == 1  # /exit only


def test_failed_doubao_auth_check_keeps_the_running_agent(tmp_path, monkeypatch):
  async def signed_out(self):
    raise RuntimeError("Run doubao login")

  monkeypatch.setattr("nemo.doubao_agent.DoubaoCodingAgent._open_session", signed_out)
  assert _try_failing_doubao_switch(tmp_path, monkeypatch, permission="bypassPermissions") == 1


def test_control_doubao_switch_stopping_first_terminates_healthy_agent(tmp_path, monkeypatch):
  async def stop_first(current, replacement, project, model, resume):
    await current.stop()
    await replacement.start(project, model, resume)

  monkeypatch.setattr("nemo.agent._start_replacement_agent", stop_first)
  assert _try_failing_doubao_switch(tmp_path, monkeypatch) == 2


def _recover_doubao_session_after_first_turn_error(tmp_path, monkeypatch):
  from nemo.turn import SessionAllocatedEvent

  saved = []
  turn_finished = asyncio.Event()

  class SessionDB(_FakeDB):
    def set_sdk_session_id(self, chat, sid, agent, endpoint_key=""):
      saved.append((chat, sid, agent, endpoint_key))

  class DroppedConnection(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      await asyncio.to_thread(on_event, SessionAllocatedEvent("durable-doubao-session"))
      raise RuntimeError("Doubao disconnected after accepting a prompt")

  class Channel(_QueuedChannel):
    async def receive(self, timeout=300):
      if self._messages and self._messages[0].text == "/exit":
        await turn_finished.wait()
      return await super().receive(timeout)

  async def handle_error(*_args, **_kwargs):
    turn_finished.set()
    return False

  channel = Channel("oc_test", [
    _command_message("first task", "om_first"),
    _command_message("/exit", "om_exit"),
  ])
  _mock_doubao_chat(monkeypatch, channel, lambda *_a, **_kw: DroppedConnection(), SessionDB)
  monkeypatch.setattr("nemo.agent._handle_turn_error", handle_error)
  assert asyncio.run(asyncio.wait_for(
    main_loop("oc_test", str(tmp_path), "default", agent="doubao"), timeout=5,
  )) == 0
  return saved


def test_doubao_session_is_persisted_even_without_done(tmp_path, monkeypatch):
  assert _recover_doubao_session_after_first_turn_error(tmp_path, monkeypatch) == [
    ("oc_test", "durable-doubao-session", "doubao", ""),
  ]


def test_control_doubao_done_only_persistence_loses_the_session(tmp_path, monkeypatch):
  monkeypatch.setattr("nemo.agent.SessionAllocatedEvent", type("IgnoredEvent", (), {}))
  assert _recover_doubao_session_after_first_turn_error(tmp_path, monkeypatch) == []


def test_failed_doubao_default_model_lookup_restores_the_model(tmp_path, monkeypatch):
  reset_models = []
  send = mock.AsyncMock()
  monkeypatch.setattr("nemo.agent._send_response", send)

  class MissingDefault(_FakeAgent):
    async def reset(self, _project_dir, model, resume=""):
      reset_models.append(model)
      if model == "default":
        raise RuntimeError("Doubao's default model is unavailable.")

  selection = _command_message("/model default", "om_select")
  selection.is_internal = True
  channel = _QueuedChannel("oc_test", [selection, _command_message("/exit", "om_exit")])
  _mock_doubao_chat(monkeypatch, channel, lambda *_a, **_kw: MissingDefault(), _FakeDB)
  assert asyncio.run(main_loop("oc_test", str(tmp_path), "seed", agent="doubao")) == 0
  assert reset_models == ["default", "seed"]
  assert any("Model switch to **default** failed" in call.args[2] for call in send.await_args_list)


def test_doubao_stop_finalizes_a_working_card_still_being_created(tmp_path, monkeypatch):
  from nemo.doubao_agent import _TurnOutput

  sending, stopping, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
  created = []
  updates = []

  class Agent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      await _TurnOutput("", on_event).emit(ProgressEvent("thinking", "", first=True))
      return 0.0, {}

    async def interrupt(self):
      stopping.set()
      # Give the concurrent Stopping card update a chance to run while the
      # working card is still waiting for its message ID.
      await asyncio.sleep(0.05)
      released.set()

  class Channel(_QueuedChannel):
    async def receive(self, timeout=300):
      if self._messages and self._messages[0].text == "/esc":
        await sending.wait()
      return await super().receive(timeout)

    async def send_turn_card(self, _chat_id, card):
      created.append(card.get("header", {}).get("title", {}).get("content"))
      ref = CardRef(message_id=f"om_turn_{len(created)}")
      if len(created) == 1:
        sending.set()
        await released.wait()
      return ref

    async def update_turn_card(self, ref, card, **_kwargs):
      updates.append((ref.message_id, card.get("header", {}).get("title", {}).get("content")))
      return ref

  channel = Channel("oc_test", [
    _command_message("first task", "om_work"),
    _command_message("/esc", "om_esc"),
    _command_message("/exit", "om_exit"),
  ])
  _mock_doubao_chat(monkeypatch, channel, lambda *_a, **_kw: Agent(), _FakeDB)
  assert asyncio.run(asyncio.wait_for(
    main_loop("oc_test", str(tmp_path), "default", agent="doubao"), timeout=5,
  )) == 0
  assert stopping.is_set()
  assert len(created) == 1
  assert updates[-1] == ("om_turn_1", "Stopped")


def _run_agent_switch(tmp_path, *, prior_codex_session: str = ""):
  """Helper: drive main_loop through /agent codex (then /exit).

  Returns (start_calls, send_calls). prior_codex_session controls
  whether the spy DB advertises a stored codex session id for this
  chat (resume path) or none (fresh-start path).
  """
  from nemo.channel import IncomingMessage

  start_calls: list[tuple[str, str]] = []
  send_calls: list[str] = []

  class _SwitchAgent(_FakeAgent):
    def resolve_model(self, _project_dir, model):
      return "gpt-6.3-astra" if model == "default" else model

    async def start(self, _project_dir, model, resume=""):
      start_calls.append((model, resume))

  class _SpyDB(_FakeDB):
    def get_chat_owner(self, _chat_id):
      return None

    def get_sdk_session_id(self, chat_id, agent, endpoint_key=""):
      del chat_id, endpoint_key
      if agent == "codex":
        return prior_codex_session
      return ""

    def set_sdk_session_id(self, *_args, **_kwargs):
      pass

  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_switch", msg_type="text",
      text="/agent codex", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  send_response = mock.AsyncMock()

  def _capture_send(_channel, _chat, body, _db, *_args, **_kwargs):
    send_calls.append(body)

  send_response.side_effect = _capture_send

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "a", "app_secret": "s", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _SpyDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent",
                  side_effect=lambda _p, *_, **__: _SwitchAgent()), \
       mock.patch("nemo.agent._send_response", new=send_response), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude")
    )
  assert rc == 0
  return start_calls, send_calls


def test_agent_switch_rebuilds_agent_with_new_default(tmp_path):
  """`/agent codex` from a Claude daemon must (a) stop the old
  agent, (b) build a fresh agent for codex, (c) reset model to
  Codex native default, (d) load the per-agent session id, (e)
  call agent.start with the new model + that session id."""
  start_calls, send_calls = _run_agent_switch(
    tmp_path, prior_codex_session="codex-thread-prev")
  # Two start()s: the original at boot (claude default model) and the
  # post-switch one (codex default + per-agent resume id).
  assert start_calls[0] == ("claude-opus-4-7", ""), start_calls
  assert start_calls[1] == ("default", "codex-thread-prev"), start_calls
  assert any("default model `gpt-6.3-astra`" in message for message in send_calls)


def test_agent_switch_message_says_resumed_when_prior_session_exists(tmp_path):
  """Confirmation card after /agent must tell the user their
  context is the new agent's *own* prior history — not the
  previous agent's. Otherwise users hit "did the bot forget?"
  surprises when each agent has its own session column."""
  _, send_calls = _run_agent_switch(
    tmp_path, prior_codex_session="codex-thread-9876ab")
  # Find the switch confirmation among the send_response calls.
  switch_msg = next(
    (m for m in send_calls if "Switched to agent" in m), None)
  assert switch_msg is not None, send_calls
  # Mentions resume + the codex session prefix + the cross-agent
  # isolation note.
  assert "Resuming" in switch_msg
  assert "codex" in switch_msg
  assert "codex-th" in switch_msg  # first 8 chars of stored id
  assert "does not see" in switch_msg


def test_agent_switch_message_says_fresh_when_no_prior_session(tmp_path):
  """First-time switch: new agent has no stored session id for
  this chat → the card should say "Fresh" and explain the other
  agents' transcripts are still around when you switch back."""
  _, send_calls = _run_agent_switch(tmp_path, prior_codex_session="")
  switch_msg = next(
    (m for m in send_calls if "Switched to agent" in m), None)
  assert switch_msg is not None, send_calls
  assert "Fresh" in switch_msg
  assert "codex" in switch_msg
  assert "no prior history" in switch_msg.lower()
  assert "switching back" in switch_msg.lower()


def test_model_picker_submit_switches_model(tmp_path):
  """Clicking Submit on the `/model` picker fires a card.action.trigger
  with action='model_switch:<name>'. The main loop must synthesise an
  internal /model <name>, push it back to itself, and run the regular
  /model dispatch on the next iteration so the SDK is restarted with
  the picked model."""
  from nemo.channel import IncomingMessage

  class _ReplayChannel(_QueuedChannel):
    """_QueuedChannel + a working push_back so the daemon's synthetic
    /model message actually gets replayed on the next receive(). Also
    records update_card calls so we can assert the picker gets locked."""

    def __init__(self, *a, **kw):
      super().__init__(*a, **kw)
      self.update_card_calls: list[tuple[str, object]] = []

    def push_back(self, message):
      self._messages.insert(0, message)

    async def update_card(self, card_id, card):
      self.update_card_calls.append((card_id, card))
      return card_id

  class _SpyAgent(_FakeAgent):
    def __init__(self):
      super().__init__()
      self.reset_calls: list[str] = []

    def set_endpoint(self, _endpoint):
      pass

    async def reset(self, _project_dir, model, resume=""):
      del resume
      self.reset_calls.append(model)

  agent = _SpyAgent()
  queued = _ReplayChannel("oc_test", [
    # The picker submit arrives as a card.action.trigger from the
    # operator with the model_switch:<name> action discriminator.
    # message_id is the picker card's id (relay propagates it from
    # event.context.open_message_id) — the daemon locks THIS card.
    IncomingMessage(
      event_type="card.action.trigger",
      chat_id="oc_test",
      operator_id="ou_user",
      sender_id="ou_user",
      message_id="om_picker_card",
      action_value={"action": "model_switch:claude-sonnet-4-6",
                    "chat_id": "oc_test"},
      create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude"))

  assert rc == 0
  # The synthesised /model claude-sonnet-4-6 must have driven a reset
  # to sonnet — bare "switch happened" is the contract here.
  assert "claude-sonnet-4-6" in agent.reset_calls, agent.reset_calls
  # And the picker card must have been locked to a confirmation state
  # (no form). The lock targets the picker's own message_id.
  locks = [c for c in queued.update_card_calls if c[0] == "om_picker_card"]
  assert locks, queued.update_card_calls
  locked_card = locks[-1][1]
  import json as _json
  blob = _json.dumps(locked_card, ensure_ascii=False)
  assert "select_static" not in blob and "form_action_type" not in blob
  assert "claude-sonnet-4-6" in blob
  assert "claude-opus-5" not in blob
  assert "Run `/model` for a fresh picker." in blob


@pytest.mark.parametrize("switch_before_submit", [False, True])
def test_effort_picker_submits_only_for_its_model(tmp_path, switch_before_submit):
  from nemo.coding_agent import EffortOptions

  class EffortAgent(_FakeAgent):
    def __init__(self):
      self.efforts = []

    def resolve_model(self, _project_dir, model):
      return "claude-opus-4-7" if model == "default" else model

    async def start(self, _project_dir, model, resume=""):
      assert model == "default"

    def effort_options(self, _project_dir, model):
      if model == "claude-opus-4-7":
        return EffortOptions(("low", "medium", "xhigh"), current="medium")
      return EffortOptions(("low",))

    def set_effort(self, effort):
      self.efforts.append(effort)

    def set_endpoint(self, _endpoint):
      pass

  def text(message_id, value, *, internal=False):
    return IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test", sender_id="ou_user",
      message_id=message_id, msg_type="text", text=value, is_internal=internal,
    )

  events = [text("om_open", "/effort xhigh")]
  if switch_before_submit:
    events.append(text("om_model", "/model claude-sonnet-4-6", internal=True))
  events.append(IncomingMessage(
    event_type="card.action.trigger", chat_id="oc_test",
    operator_id="ou_user", sender_id="ou_user", message_id="om_reply",
    action_value={"action": "effort_switch:native:xhigh"},
  ))
  events.append(text("om_exit", "/exit"))
  channel = _QueuedChannel("oc_test", events)
  channel.update_status = mock.AsyncMock()
  agent = EffortAgent()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "user@example.com",
  }), mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()) as send, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    assert asyncio.run(main_loop(
      "oc_test", str(tmp_path), "default", agent="claude",
    )) == 0

  cards = [card for card in channel.cards
           if card.get("header", {}).get("title", {}).get("content") == "Reasoning Effort"]
  assert len(cards) == 1
  assert "backend setting (medium)" in cards[0]["body"]["elements"][0]["content"]
  channel.update_status.assert_any_await(
    "claude-opus-4-7", "idle", "claude", effort="Default medium",
  )
  form = cards[0]["body"]["elements"][1]
  assert [item["value"] for item in form["elements"][0]["options"]] == [
    "effort_switch:native:xhigh",
  ]
  if switch_before_submit:
    assert "xhigh" not in agent.efforts
    channel.update_status.assert_any_await("claude-sonnet-4-6", "idle", "claude", effort="")
    assert any("picker expired" in call.args[2] for call in send.await_args_list)
  else:
    assert agent.efforts == ["", "xhigh"]
    channel.update_status.assert_any_await("claude-opus-4-7", "idle", "claude", effort="xhigh")


def test_model_filter_narrows_the_picker_options():
  """`/model opus` filters the dropdown. Matching legacy slugs stay
  reachable through the filter (they are omitted from the unfiltered
  picker), and matching is a case-insensitive substring over both the
  label and the canonical name."""
  from nemo.agent import _model_picker_options
  from nemo.agent_factory import model_catalog_for_agent

  with mock.patch("nemo.presets.load_presets", return_value={}):
    catalog = model_catalog_for_agent("claude")
  narrowed = _model_picker_options(catalog, "OPUS")
  everything = _model_picker_options(catalog)

  names = [name for _label, name in narrowed]
  assert names, narrowed
  assert all("opus" in name for name in names), narrowed
  # Alias + visible family + legacy legacy slugs matching the filter.
  assert "opus" in names
  assert "claude-opus-5" in names
  assert "claude-opus-4-7" in names
  # …but the unfiltered picker still hides legacy slugs.
  assert "claude-opus-4-7" not in [name for _l, name in everything]


def test_model_filter_label_neutralizes_card_markup():
  """The filter is arbitrary user text echoed into the card — it must
  not smuggle a tag or a code-span terminator in, and it is capped."""
  from nemo.agent import _model_filter_label

  assert _model_filter_label("<font color='red'>x</font>") \
    == "‹font color='red'›x‹/font›"
  assert "`" not in _model_filter_label("a`b")
  assert len(_model_filter_label("x" * 100)) == 61  # 60 + ellipsis


@pytest.mark.parametrize("filter_text", ["", "haiku"])
def test_send_model_picker_lists_models_only_in_the_dropdown(filter_text):
  from nemo.agent import _send_model_picker
  from nemo.commands import AgentContext

  class _CardChannel:
    token = "tok"

    def __init__(self):
      self.cards: list[object] = []

    async def send_card(self, _chat_id, card):
      self.cards.append(card)
      return "om_card"

  ch = _CardChannel()
  ctx = AgentContext(model="claude-opus-5", project_dir="", start_time=0)
  ctx.agent = "claude"
  db = _FakeDB("")
  with mock.patch("nemo.presets.load_presets", return_value={}):
    asyncio.run(_send_model_picker(
      ch, "oc_test", "", ctx, db, filter_text=filter_text))

  assert len(ch.cards) == 1
  card = ch.cards[0]
  form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
  select = next(e for e in form["elements"] if e["tag"] == "select_static")
  values = {o["value"] for o in select["options"]}
  body = "\n".join(
    e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown"
  )
  assert "Current model: **claude-opus-5**" in body
  assert "claude-haiku-5-5" not in body
  if filter_text:
    assert values == {
      "model_switch:claude-haiku-4-5", "model_switch:claude-haiku-5-5", "model_switch:haiku",
    }
    assert "matching `haiku`" in body
  else:
    assert "model_switch:claude-opus-5" in values
    assert "model_switch:claude-haiku-5-5" in values
    assert "`/model FILTER`" in body


def test_send_model_picker_reports_a_filter_with_no_matches():
  """A filter with no matches points the user back to the picker."""
  from nemo.agent import _send_model_picker
  from nemo.commands import AgentContext

  class _CardChannel:
    token = "tok"

    def __init__(self):
      self.cards: list[object] = []

    async def send_card(self, _chat_id, card):
      self.cards.append(card)
      return "om_card"

  ch = _CardChannel()
  ctx = AgentContext(model="claude-opus-5", project_dir="", start_time=0)
  ctx.agent = "claude"
  db = _FakeDB("")
  send = mock.AsyncMock()
  with mock.patch("nemo.presets.load_presets", return_value={}), \
       mock.patch("nemo.agent._send_response", new=send):
    asyncio.run(_send_model_picker(
      ch, "oc_test", "", ctx, db, filter_text="no-such-model"))

  assert ch.cards == []
  send.assert_awaited_once()
  body = send.await_args.args[2]
  assert "No model matches `no-such-model`" in body
  assert "Run `/model`" in body
  assert "claude-opus-5" not in body


def test_model_picker_submit_unauthorized_is_ignored(tmp_path):
  """A submit from a sender who is not the operator/coowner/guest must
  NOT swap the model — otherwise any chat member could hijack /model
  by clicking the picker card."""
  from nemo.channel import IncomingMessage

  class _ReplayChannel(_QueuedChannel):
    def push_back(self, message):
      self._messages.insert(0, message)

  class _SpyAgent(_FakeAgent):
    def __init__(self):
      super().__init__()
      self.reset_calls: list[str] = []

    def set_endpoint(self, _endpoint):
      pass

    async def reset(self, _project_dir, model, resume=""):
      del resume
      self.reset_calls.append(model)

  agent = _SpyAgent()
  queued = _ReplayChannel("oc_test", [
    IncomingMessage(
      event_type="card.action.trigger",
      chat_id="oc_test",
      # operator_id is some random user, not "ou_user" (the daemon's
      # operator per _FakeChannel.resolve_operator_and_bot).
      operator_id="ou_stranger",
      sender_id="ou_stranger",
      action_value={"action": "model_switch:claude-sonnet-4-6",
                    "chat_id": "oc_test"},
      create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude"))
  assert rc == 0
  assert agent.reset_calls == [], agent.reset_calls


def test_agent_picker_submit_switches_agent(tmp_path):
  """Clicking Submit on the `/agent` picker fires a card.action.trigger
  with action='agent_switch:<name>'. The main loop must synthesise an
  internal /agent <name>, push it back, and run the regular /agent
  dispatch on the next iteration so build_coding_agent is rebuilt with
  the picked kind and the picker card is locked."""
  from nemo.channel import IncomingMessage

  class _ReplayChannel(_QueuedChannel):
    def __init__(self, *a, **kw):
      super().__init__(*a, **kw)
      self.update_card_calls: list[tuple[str, object]] = []

    def push_back(self, message):
      self._messages.insert(0, message)

    async def update_card(self, card_id, card):
      self.update_card_calls.append((card_id, card))
      return card_id

  builds: list[str] = []

  def _build(kind, *a, **kw):
    del a, kw
    builds.append(kind)
    return _FakeAgent()

  queued = _ReplayChannel("oc_test", [
    IncomingMessage(
      event_type="card.action.trigger",
      chat_id="oc_test",
      operator_id="ou_user",
      sender_id="ou_user",
      message_id="om_agent_picker_card",
      action_value={"action": "agent_switch:codex", "chat_id": "oc_test"},
      create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", side_effect=_build), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude"))

  assert rc == 0
  # build_coding_agent should have been called once at startup for claude
  # AND again for the synthesised /agent codex switch.
  assert "claude" in builds and "codex" in builds, builds
  # The picker card must have been locked to a confirmation state — same
  # message_id the click came from, no form survives the lock.
  locks = [c for c in queued.update_card_calls if c[0] == "om_agent_picker_card"]
  assert locks, queued.update_card_calls
  locked_card = locks[-1][1]
  import json as _json
  blob = _json.dumps(locked_card, ensure_ascii=False)
  assert "select_static" not in blob and "form_action_type" not in blob
  assert "codex" in blob


def test_codex_agent_rejects_claude_model_switch(tmp_path):
  from nemo.channel import IncomingMessage

  class _TrackResetAgent(_FakeAgent):
    def __init__(self):
      self.reset = mock.AsyncMock()

  agent = _TrackResetAgent()
  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_model",
      msg_type="text",
      # Internal selection (a stale picker submitted after /agent codex).
      text="/model claude-sonnet-4-6",
      create_time="1",
      is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test",
      sender_id="ou_user",
      message_id="om_exit",
      msg_type="text",
      text="/exit",
      create_time="2",
    ),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id",
    "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()) as send_response, \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(
      main_loop("oc_test", str(tmp_path), "gpt-5.5", agent="codex")
    )

  assert result == 0
  agent.reset.assert_not_awaited()
  call = next(
    c for c in send_response.await_args_list
    if "claude-sonnet-4-6" in c.args[2]
  )
  body = call.args[2]
  assert "Unknown model" in body
  assert "codex" in body
  assert "Run `/model`" in body
  assert "Available:" not in body


# ---------------------------------------------------------------------------
# Done-card tiered fallback
# ---------------------------------------------------------------------------


class _FakeUpdateChannel:
  """Channel stub exposing a controllable synchronous turn-card update."""

  def __init__(self, outcomes):
    # outcomes: list where each item is either an Exception (raise) or a
    # string (return as new card id). Consumed in order.
    self._outcomes = list(outcomes)
    self.calls = []  # captured (message_id, card) tuples
    self.token = "tok"

  def update_turn_card(self, ref, card, *, force=False):
    self.calls.append((ref.message_id, card))
    outcome = self._outcomes.pop(0)
    if isinstance(outcome, Exception):
      raise outcome
    return CardRef(message_id=outcome, card_id=ref.card_id)


def _run_fallback(channel, final_text="answer body", compact_notice="",
                  thinking=None, send_text=None):
  """Drive _update_done_card_with_fallback with identity await_channel."""
  register_calls = []
  return _update_done_card_with_fallback(
    channel=channel,
    chat_id="oc_test",
    turn_card=CardRef(message_id="om_card0"),
    final_text=final_text,
    thinking=thinking or [],
    elapsed=1,
    usage={"input_tokens": 1},
    await_channel=lambda x: x,
    register_msg=lambda msg_id, chat_id: register_calls.append((msg_id, chat_id)),
    compact_notice=compact_notice,
    send_text_fallback=send_text,
  )


def _button_values(node):
  """Every button's ``value`` dict, wherever it sits in the card."""
  if isinstance(node, dict):
    if node.get("tag") == "button":
      yield node.get("value") or {}
    for child in node.values():
      yield from _button_values(child)
  elif isinstance(node, list):
    for child in node:
      yield from _button_values(child)


def test_the_working_card_buttons_carry_the_chat_id():
  """``_build_working_card`` must FORWARD chat_id, not swallow it.

  chat_id is baked into every button's ``value.chat_id`` (Stop,
  AskUserQuestion). Dropping it leaves the click routing entirely on the
  relay's ``open_chat_id`` fallback — which a V2 form submit does not always
  carry (that is how the /model picker shipped broken once).
  """
  card = _build_working_card(None, "oc_abc", steps=[])

  values = list(_button_values(card))
  assert values, "the working card lost its Stop button"
  assert all(v.get("chat_id") == "oc_abc" for v in values)


def test_control_without_the_forward_a_button_has_no_chat_id():
  """Permanent control: the builder's default is the bug being fixed."""
  values = list(_button_values(cards.build_working_card(steps=[])))
  assert values and all(v.get("chat_id") == "" for v in values)


def test_done_card_full_body_success_single_update():
  channel = _FakeUpdateChannel(outcomes=["om_card1"])
  result = _run_fallback(channel)
  assert result.message_id == "om_card1"
  assert len(channel.calls) == 1


def test_control_legacy_done_footer_displays_the_session_prefix(monkeypatch):
  usage_text = cards._usage_text
  monkeypatch.setattr(cards, "_usage_text",
                      lambda usage: f"{usage_text(usage)} | session: codex-th")
  channel = _FakeUpdateChannel(outcomes=["om_card1"])
  _run_fallback(channel)
  _, card = channel.calls[0]
  assert card["body"]["elements"][-1]["content"] == (
    "<font color='grey'>i 1 · cr 0 · o 0 | session: codex-th</font>")


def test_done_card_fallback_preserves_compact_notice():
  channel = _FakeUpdateChannel(outcomes=["om_card1"])
  result = _run_fallback(
    channel,
    compact_notice="Context compacted: 12k -> 4k tokens",
    thinking=[cards.ThinkingStep("tool", "Read: a.py")],
  )
  assert result.message_id == "om_card1"
  _, card = channel.calls[0]
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "collapsible_panel"
  assert elements[1]["content"] == "answer body"
  assert "Context compacted" in elements[2]["content"]
  assert elements[2]["tag"] == "markdown"
  assert elements[-1] is elements[3]


def test_done_card_transport_error_recovers_via_preview_retry():
  # Tier 1 fails with RemoteDisconnected (transport), tier 2 (preview)
  # succeeds. No file upload should happen.
  transport_err = ConnectionError("Remote end closed connection without response")
  channel = _FakeUpdateChannel(outcomes=[transport_err, "om_card1"])

  # Even a tiny body must still go through preview retry, not file upload,
  # since the first failure was transport (not content-size).
  with mock.patch("nemo.lark.api.upload_file") as upload, \
       mock.patch("nemo.lark.api.send_file") as send_file:
    result = _run_fallback(channel, final_text="short answer")

  assert result.message_id == "om_card1"
  assert len(channel.calls) == 2
  upload.assert_not_called()
  send_file.assert_not_called()


def test_done_card_falls_back_to_file_when_preview_also_fails():
  # Both tier 1 and tier 2 fail — tier 3 uploads file and updates card.
  err1 = ConnectionError("closed")
  err2 = ConnectionError("closed again")
  channel = _FakeUpdateChannel(outcomes=[err1, err2, "om_card_final"])

  with mock.patch("nemo.lark.api.upload_file", return_value="file_key_1") as upload, \
       mock.patch("nemo.lark.api.send_file") as send_file:
    result = _run_fallback(channel, final_text="body " * 50)

  assert result.message_id == "om_card_final"
  assert len(channel.calls) == 3
  upload.assert_called_once()
  send_file.assert_called_once()
  # Third card body should include the "sent as file" note.
  _, final_card = channel.calls[2]
  serialized = repr(final_card)
  assert "sent as file" in serialized


def test_done_card_auth_error_skips_fallback_chain():
  # HTTPError 403 → not retriable; no tier 2/3 attempts.
  import http.client
  http_err = urllib.error.HTTPError(
    url="http://x", code=403, msg="forbidden",
    hdrs=http.client.HTTPMessage(), fp=None,
  )
  channel = _FakeUpdateChannel(outcomes=[http_err])

  with mock.patch("nemo.lark.api.upload_file") as upload, \
       mock.patch("nemo.lark.api.send_file") as send_file:
    result = _run_fallback(channel)

  # Returns the original card id; only one update_card attempt made.
  assert result.message_id == "om_card0"
  assert len(channel.calls) == 1
  upload.assert_not_called()
  send_file.assert_not_called()


def test_done_card_unwritable_posts_the_answer_as_text():
  # Once the CardKit entity is the only card transport, an unwritable card has
  # no second card to fall back to — the ANSWER must still arrive, as text.
  import http.client
  http_err = urllib.error.HTTPError(
    url="http://x", code=403, msg="forbidden",
    hdrs=http.client.HTTPMessage(), fp=None,
  )
  channel = _FakeUpdateChannel(outcomes=[http_err])
  sent = []

  with mock.patch("nemo.lark.api.upload_file") as upload:
    result = _run_fallback(channel, send_text=sent.append)

  assert result.message_id == "om_card0"
  assert sent == ["answer body"]
  upload.assert_not_called()


def test_a_dead_transport_still_delivers_the_answer_as_text():
  # Terminal path: the full card, the preview card AND the file fallback all
  # fail. There is no card left, so the text must be posted — losing it is the
  # only genuinely unacceptable outcome.
  channel = _FakeUpdateChannel(
    outcomes=[ConnectionError("a"), ConnectionError("b")])
  sent = []

  with mock.patch(
    "nemo.lark.api.upload_file", side_effect=ConnectionError("dead"),
  ):
    result = _run_fallback(
      channel, final_text="body " * 50, send_text=sent.append)

  assert len(channel.calls) == 2  # full + preview, no file-preview PATCH
  assert len(sent) == 1
  assert sent[0].startswith("body body")


def test_control_without_the_text_fallback_a_dead_transport_loses_the_answer():
  # The control: identical failure, but no send_text_fallback wired. Nothing
  # is delivered, which is exactly the bug the fallback exists to prevent.
  channel = _FakeUpdateChannel(
    outcomes=[ConnectionError("a"), ConnectionError("b")])

  with mock.patch(
    "nemo.lark.api.upload_file", side_effect=ConnectionError("dead"),
  ):
    result = _run_fallback(channel, final_text="body " * 50)

  assert result.message_id == "om_card0"
  assert len(channel.calls) == 2


def test_done_card_oversized_body_uploads_file_without_doomed_patch():
  # The empty-card bug: Lark 200s an oversized card but renders it EMPTY, so
  # we must detect oversize proactively and never PATCH the doomed card.
  from nemo.cards import LARK_CARD_BYTE_LIMIT
  channel = _FakeUpdateChannel(outcomes=["om_card_file"])
  huge_body = "x" * (LARK_CARD_BYTE_LIMIT + 5000)

  with mock.patch("nemo.lark.api.upload_file", return_value="fk") as upload, \
       mock.patch("nemo.lark.api.send_file") as send_file:
    result = _run_fallback(channel, final_text=huge_body)

  # No oversized full_card was ever sent — the single update_card call carries
  # only the short preview, and the body went out as a file.
  upload.assert_called_once()
  send_file.assert_called_once()
  assert len(channel.calls) == 1
  _, preview_card = channel.calls[0]
  assert "sent as file" in repr(preview_card)
  assert result.message_id == "om_card_file"


def test_done_card_huge_timeline_attaches_file_and_updates_normally():
  # A huge timeline must be preserved as a .md file while the (now bounded)
  # done card still PATCHes normally — the inline panel is trimmed, not empty.
  from nemo.cards import ThinkingStep, timeline_overflows
  huge_thinking = []
  for i in range(1500):
    huge_thinking.append(
      ThinkingStep("thinking", f"reasoning block {i} " + "x" * 120))
    huge_thinking.append(ThinkingStep("tool", f"Read: file_{i}.py"))
  assert timeline_overflows(huge_thinking)
  channel = _FakeUpdateChannel(outcomes=["om_card1"])

  with mock.patch("nemo.lark.api.upload_file", return_value="fk") as upload, \
       mock.patch("nemo.lark.api.send_file") as send_file:
    result = _run_fallback(channel, thinking=huge_thinking)

  # Timeline went out as a file…
  upload.assert_called_once()
  send_file.assert_called_once()
  # …and the done card still updated in a single normal PATCH.
  assert result.message_id == "om_card1"
  assert len(channel.calls) == 1


def test_should_send_plain_text_for_short_natural_language():
  assert _should_send_plain_text("收到，我现在去看发送链路。")


def test_should_send_plain_text_for_simple_two_sentence_reply():
  text = "我已经看过了。接下来会把策略收口到 Nemo。"
  assert _should_send_plain_text(text)


def test_should_not_send_plain_text_for_code_fence():
  assert not _should_send_plain_text("这里有代码：\n```python\nprint('hi')\n```")
  assert not _should_send_plain_text("运行 `nemo --help` 看一下。")


def test_should_not_send_plain_text_for_list_link_and_emphasis():
  assert not _should_send_plain_text("- one")
  assert not _should_send_plain_text("- one\n- two")
  assert not _should_send_plain_text("+ one")
  assert not _should_send_plain_text("1. one")
  assert not _should_send_plain_text("1) one")
  assert not _should_send_plain_text("详情见 [文档](https://example.com)")
  assert not _should_send_plain_text("这是 **重点**。")
  assert not _should_send_plain_text("这是 *强调*。")
  assert not _should_send_plain_text("这是 __重点__。")
  assert not _should_send_plain_text("这是 ~~删除线~~。")


def test_should_not_send_plain_text_for_control_tags():
  assert not _should_send_plain_text('<at user_id="all">everyone</at> 请看这里')


def test_should_not_send_plain_text_for_structured_multiline_layout():
  assert not _should_send_plain_text("第一段。\n\n第二段。")
  assert not _should_send_plain_text("一\n二\n三\n四")
  assert not _should_send_plain_text("# 标题\n内容")
  assert not _should_send_plain_text("> 引用")
  assert not _should_send_plain_text("| a | b |\n| - | - |")
  assert not _should_send_plain_text("标题\n---")


def test_send_response_uses_plain_text_for_short_reply():
  channel = _RecordingChannel("oc_test")
  db = mock.Mock()

  with mock.patch("nemo.agent._register_msg"):
    msg_id = asyncio.run(
      _send_response(channel, "oc_test", "收到，我现在去处理。", db)
    )

  assert msg_id == "om_text"
  assert channel.sent_texts == [("oc_test", "收到，我现在去处理。")]
  assert channel.sent_cards == []
  db.record_sent.assert_called_once_with(
    "om_text", text="收到，我现在去处理。", chat_id="oc_test")


def test_send_response_uses_card_for_structured_markdown():
  channel = _RecordingChannel("oc_test")
  db = mock.Mock()
  text = "- first\n- second"

  with mock.patch("nemo.agent._register_msg"):
    msg_id = asyncio.run(_send_response(channel, "oc_test", text, db))

  assert msg_id == "om_card"
  assert channel.sent_texts == []
  assert len(channel.sent_cards) == 1
  db.record_sent.assert_called_once_with("om_card", text=text, chat_id="oc_test")


def test_send_response_uses_card_for_inline_code():
  channel = _RecordingChannel("oc_test")
  db = mock.Mock()
  text = "运行 `nemo --help` 看一下。"

  with mock.patch("nemo.agent._register_msg"):
    msg_id = asyncio.run(_send_response(channel, "oc_test", text, db))

  assert msg_id == "om_card"
  assert channel.sent_texts == []
  assert len(channel.sent_cards) == 1
  db.record_sent.assert_called_once_with("om_card", text=text, chat_id="oc_test")


def test_send_response_uses_card_for_control_tags():
  channel = _RecordingChannel("oc_test")
  db = mock.Mock()
  text = '<at user_id="all">everyone</at> 请看这里'

  with mock.patch("nemo.agent._register_msg"):
    msg_id = asyncio.run(_send_response(channel, "oc_test", text, db))

  assert msg_id == "om_card"
  assert channel.sent_texts == []
  assert len(channel.sent_cards) == 1
  db.record_sent.assert_called_once_with("om_card", text=text, chat_id="oc_test")


def test_send_response_uses_card_for_structured_multiline_layout():
  channel = _RecordingChannel("oc_test")
  db = mock.Mock()
  text = "第一段。\n\n第二段。"

  with mock.patch("nemo.agent._register_msg"):
    msg_id = asyncio.run(_send_response(channel, "oc_test", text, db))

  assert msg_id == "om_card"
  assert channel.sent_texts == []
  assert len(channel.sent_cards) == 1
  db.record_sent.assert_called_once_with("om_card", text=text, chat_id="oc_test")


# ---------------------------------------------------------------------------
# Pending message merging
# ---------------------------------------------------------------------------

from nemo.channel import IncomingMessage as _IM


def _msg(text: str, **kw) -> _IM:
  return _IM(event_type="message", chat_id="oc_test",
             sender_id="ou_user", msg_type="text", text=text,
             message_id=kw.get("message_id", "om_1"),
             create_time=kw.get("create_time", "1"), **{
               k: v for k, v in kw.items()
               if k not in ("message_id", "create_time")
             })


def test_merge_pending_empty():
  assert _merge_pending([]) is None


def test_merge_pending_single():
  m = _msg("hello")
  result = _merge_pending([m])
  assert result is m


def test_merge_pending_multiple_text():
  msgs = [
    _msg("帮我改一下登录页", message_id="om_1", create_time="1"),
    _msg("就是那个颜色太丑了", message_id="om_2", create_time="2"),
    _msg("改成蓝色的", message_id="om_3", create_time="3"),
  ]
  result = _merge_pending(msgs)
  assert isinstance(result, _IM)
  assert "[用户在上一轮工作期间发送了 3 条消息]" in result.text
  assert "帮我改一下登录页" in result.text
  assert "改成蓝色的" in result.text
  # Uses last message's id and create_time
  assert result.message_id == "om_3"
  assert result.create_time == "3"


def test_merge_pending_with_non_text():
  """Non-text messages (card actions) are returned separately."""
  text_msg = _msg("hello", message_id="om_1")
  card_msg = _IM(event_type="card.action.trigger", chat_id="oc_test",
                 action_value={"action": "approve"})
  result = _merge_pending([text_msg, card_msg])
  # Returns tuple: (merged_text, [non_text_msgs])
  assert isinstance(result, tuple)
  merged, others = result
  assert merged.text == "hello"  # single text msg, no header
  assert len(others) == 1
  assert others[0].event_type == "card.action.trigger"


def _internal_msg(text: str) -> _IM:
  return _IM(event_type="im.message.receive_v1", chat_id="oc_test",
             sender_id="", msg_type="text", text=text,
             message_id="idle_x", is_internal=True)


def test_merge_pending_never_mixes_internal_with_user_text():
  # A merged batch keeps ONE sender. Folding a Nemo-synthesised internal
  # message (sender "") in front of the user's text made the whole batch look
  # like an unknown sender, so the authorization check dropped it — user
  # message included (2026-10-29, oc_956058b1…: "继续给我盯一下" vanished
  # behind a stranded background-task notification).
  internal = _internal_msg("[后台任务通知] 任务 `be4bsak2p` 状态：stopped")
  user = _msg("继续给我盯一下", message_id="om_9")

  merged, others = _merge_pending([internal, user])

  assert merged.text == "继续给我盯一下"
  assert merged.sender_id == "ou_user"
  assert merged.is_internal is False
  # The injection rides as its own queue entry, still marked internal so it
  # keeps bypassing the human-sender check.
  assert [m.text for m in others] == [internal.text]
  assert others[0].is_internal is True


def test_control_merging_internal_text_takes_the_internal_sender():
  """Permanent control for the same-origin merge rule.

  With every text message in one bucket (the pre-fix behaviour) the batch is
  owned by the internal message's EMPTY sender — the exact value the main loop
  rejects with "Skipping: unauthorized sender", taking the user's real message
  down with it.
  """
  internal = _internal_msg("[后台任务通知] …")
  user = _msg("继续给我盯一下", message_id="om_9")

  with mock.patch("nemo.agent._merge_group", lambda msg: "user"):
    merged = _merge_pending([internal, user])

  assert merged.sender_id == ""
  assert "继续给我盯一下" in merged.text


def test_requeue_pending_merges():
  """_requeue_pending pushes a single merged message back."""
  pushed: list[_IM] = []

  class _FakeCh:
    def push_back(self, msg):
      pushed.append(msg)

  msgs = [
    _msg("first", message_id="om_1"),
    _msg("second", message_id="om_2"),
  ]
  _requeue_pending(msgs, _FakeCh())  # type: ignore[arg-type]
  assert len(pushed) == 1
  assert "[用户在上一轮工作期间发送了 2 条消息]" in pushed[0].text
  assert "first" in pushed[0].text
  assert "second" in pushed[0].text


def test_merge_pending_real_event_type():
  """Real Lark/relay messages carry event_type='im.message.receive_v1';
  they must still be recognized as text and merged. Regression for a bug
  where the filter accepted only 'message'/'' so production messages got
  re-pushed one-by-one instead of merged."""
  msgs = [
    _IM(event_type="im.message.receive_v1", chat_id="oc_test",
        sender_id="ou_user", msg_type="text", text="第一条",
        message_id="om_1", create_time="1"),
    _IM(event_type="im.message.receive_v1", chat_id="oc_test",
        sender_id="ou_user", msg_type="text", text="第二条",
        message_id="om_2", create_time="2"),
    _IM(event_type="im.message.receive_v1", chat_id="oc_test",
        sender_id="ou_user", msg_type="text", text="第三条",
        message_id="om_3", create_time="3"),
  ]
  result = _merge_pending(msgs)
  assert isinstance(result, _IM), \
    f"expected single merged IncomingMessage, got {type(result).__name__}"
  assert "[用户在上一轮工作期间发送了 3 条消息]" in result.text
  assert "第一条" in result.text and "第三条" in result.text
  assert result.message_id == "om_3"


def test_user_message_event_accepts_lark_receive_and_legacy_types():
  assert _is_user_message_event(_IM(event_type="im.message.receive_v1")) is True
  assert _is_user_message_event(_IM(event_type="message")) is True
  assert _is_user_message_event(_IM(event_type="")) is True


def test_reaction_event_is_not_user_message_event():
  msg = _IM(
    event_type="im.message.reaction.created_v1",
    chat_id="oc_test",
    sender_id="ou_user",
    message_id="om_target",
    text="Yes",
  )
  assert _is_user_message_event(msg) is False


def test_merge_pending_after_recall():
  """Recalling a message should leave it out of the merge."""
  msgs = [
    _msg("first", message_id="om_1"),
    _msg("second", message_id="om_2"),
    _msg("third", message_id="om_3"),
  ]
  # Simulate recall of om_2
  recalled_id = "om_2"
  msgs[:] = [m for m in msgs if m.message_id != recalled_id]

  result = _merge_pending(msgs)
  assert isinstance(result, _IM)
  assert "[用户在上一轮工作期间发送了 2 条消息]" in result.text
  assert "first" in result.text
  assert "second" not in result.text
  assert "third" in result.text


def test_merge_pending_all_recalled():
  """If all messages are recalled, nothing to merge."""
  msgs = [_msg("only", message_id="om_1")]
  msgs[:] = [m for m in msgs if m.message_id != "om_1"]
  assert _merge_pending(msgs) is None


# ---------------------------------------------------------------------------
# _in_turn_filtered_out — bug fix: in-turn watcher must apply mention filter
# so non-bot-directed chat doesn't get pulled into the pending queue when
# need_mention is on. Pre-fix, OneSecond reactions were attached to messages
# that weren't even directed at the bot, and those messages were re-queued
# back into the channel after the turn (causing nemo to "respond" to chatter
# between teammates).
# ---------------------------------------------------------------------------


def _never_own(_mid: str) -> bool:
  return False


def test_in_turn_filtered_out_skips_unmentioned_message():
  msg = IncomingMessage(
    event_type="message", chat_id="oc_x",
    text="hey teammate", mentions=[],
  )
  assert _in_turn_filtered_out(msg, "ou_bot", _never_own) is True


def test_in_turn_filtered_out_keeps_mentioned_message():
  msg = IncomingMessage(
    event_type="message", chat_id="oc_x",
    text="@nemo do thing",
    mentions=[{"id": "ou_bot", "name": "nemo"}],
  )
  assert _in_turn_filtered_out(msg, "ou_bot", _never_own) is False


def test_in_turn_filtered_out_keeps_reply_to_own_card():
  msg = IncomingMessage(
    event_type="message", chat_id="oc_x",
    text="follow up", mentions=[], parent_id="om_bot_card",
  )
  is_own = lambda mid: mid == "om_bot_card"  # noqa: E731
  assert _in_turn_filtered_out(msg, "ou_bot", is_own) is False


def test_in_turn_filtered_out_skips_reply_to_other_user():
  msg = IncomingMessage(
    event_type="message", chat_id="oc_x",
    text="agreeing with you", mentions=[], parent_id="om_other_user",
  )
  is_own = lambda mid: mid == "om_bot_card"  # noqa: E731
  assert _in_turn_filtered_out(msg, "ou_bot", is_own) is True


# ---------------------------------------------------------------------------
# _format_rate_limit_notice
# ---------------------------------------------------------------------------

def test_format_rate_limit_notice_rejected_with_resets_in_minutes():
  """Rejected status renders with red marker, type, utilization, and ETA."""
  import time as _time
  ev = RateLimitNoticeEvent(
    status="rejected",
    rate_limit_type="five_hour",
    resets_at=int(_time.time()) + 12 * 60,
    utilization=0.99,
  )
  out = _format_rate_limit_notice(ev)
  assert out.startswith("⛔ Rate limit hit")
  assert "(five_hour)" in out
  assert "99% used" in out
  assert "resets in 12m" in out


def test_format_rate_limit_notice_warning_renders_yellow_marker():
  ev = RateLimitNoticeEvent(status="allowed_warning", utilization=0.9)
  out = _format_rate_limit_notice(ev)
  assert out.startswith("⚠️ Rate limit warning")
  assert "90% used" in out


def test_format_rate_limit_notice_allowed_clears_to_empty():
  """Status returning to 'allowed' clears the banner — caller treats '' as hide."""
  ev = RateLimitNoticeEvent(status="allowed", rate_limit_type="five_hour")
  assert _format_rate_limit_notice(ev) == ""


def test_format_rate_limit_notice_resets_in_hours():
  import time as _time
  ev = RateLimitNoticeEvent(
    status="rejected",
    resets_at=int(_time.time()) + 3 * 3600 + 25 * 60,
  )
  out = _format_rate_limit_notice(ev)
  assert "resets in 3h 25m" in out


def test_format_rate_limit_notice_past_reset_omits_eta():
  """If resets_at is already in the past, drop the misleading 'resets in -Ns'."""
  import time as _time
  ev = RateLimitNoticeEvent(
    status="rejected",
    resets_at=int(_time.time()) - 30,
  )
  out = _format_rate_limit_notice(ev)
  assert "resets in" not in out


def test_working_card_retries_on_first_create_failure(tmp_path):
  """Regression: 0.4.8 and earlier — when the first send_card for a
  turn's working card fails (transient `Remote end closed connection
  without response` from Lark), _ensure_card logged the error and left
  _turn_card_id None. Every subsequent progress event silently no-op'd
  the update, so the user saw no working indicator for the rest of the
  turn — sometimes minutes of dead air before the final answer card.

  Fix: _update_working retries _ensure_card when the card is still
  missing. This test drives a turn with multiple ProgressEvents and a
  send_card that fails once then succeeds, and asserts the second
  progress event causes a retry that actually produces a card.
  """
  from nemo.channel import IncomingMessage

  send_card_calls: list[object] = []
  update_card_calls: list[object] = []
  # Distinguish the start card (always sent first by main_loop) from
  # the working card created on the first ProgressEvent.
  _state = {"working_create_attempts": 0}

  class _FlakyChannel(_FakeChannel):
    async def send_card(self, _chat_id, card):
      send_card_calls.append(card)
      # First send_card is the daemon's start card — let it succeed so
      # we're testing the working-card failure path specifically.
      if len(send_card_calls) == 1:
        return "om_start"
      _state["working_create_attempts"] += 1
      # The 2nd send_card is _ensure_card on the first ProgressEvent.
      # Fail it the way Lark did at 15:04:36 — the connection drops
      # before a response comes back. Later attempts (retry on
      # subsequent _update_working calls) succeed.
      if _state["working_create_attempts"] == 1:
        raise ConnectionError("Remote end closed connection without response")
      return "om_working"

    async def update_card(self, card_id, card):
      update_card_calls.append((card_id, card))
      return card_id

  class _MultiProgressAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        # `first=True` triggers _ensure_card — the failure we're
        # regressing against. Subsequent first=False events drive
        # _update_working, which is where the retry must happen.
        on_event(ProgressEvent(kind="tool", summary="Read", first=True))
        on_event(ProgressEvent(kind="tool", summary="Grep", first=False))
        on_event(ProgressEvent(kind="tool", summary="Edit", first=False))
        on_event(AnswerEvent("done"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _FlakyChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="hi", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ]
  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_MultiProgressAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  # Before the fix: _ensure_card failed once on the first ProgressEvent
  # and _turn_card_id stayed None, so every subsequent _update_working
  # short-circuited at `if not _turn_card_id: return`. update_card was
  # never called for the rest of the turn.
  #
  # After the fix: the very next _update_working in the same first
  # event retries _ensure_card, the second send_card succeeds, and
  # later progress events PATCH that card via update_card.
  #
  # update_card is the right oracle here — send_card alone is noisy
  # because main_loop's `else` branch in the DoneEvent handler also
  # calls send_card (via _send_response) when the working card never
  # materialised, masking the bug if you only count send_card.
  assert len(update_card_calls) >= 1, (
    f"working card never recovered: 0 update_card calls "
    f"(send_card attempts={len(send_card_calls)}, "
    f"working_creates={_state['working_create_attempts']})"
  )


def test_working_card_retry_also_triggered_by_answer_event(tmp_path):
  """Companion to test_working_card_retries_on_first_create_failure:
  the retry path lives in `_update_working`, which is called from the
  ProgressEvent handler *and* from the AnswerEvent handler (and from
  RateLimit / Compact handlers). A turn whose only events are
  (first=True ProgressEvent that fails to create the card) + an
  AnswerEvent must still produce a working card via the AnswerEvent's
  retry — otherwise text-only turns (no follow-up tool calls) would
  stay silent after one transient blip.

  Without the fix: 0 successful card creates, 0 update_card calls.
  With the fix: AnswerEvent's _update_working calls _ensure_card again,
  the second send_card succeeds, and the AnswerEvent's update_card
  fires.
  """
  from nemo.channel import IncomingMessage

  send_card_calls: list[object] = []
  update_card_calls: list[object] = []
  _state = {"working_create_attempts": 0}

  class _FlakyChannel(_FakeChannel):
    async def send_card(self, _chat_id, card):
      send_card_calls.append(card)
      if len(send_card_calls) == 1:
        return "om_start"  # start card unrelated to the working card
      _state["working_create_attempts"] += 1
      if _state["working_create_attempts"] == 1:
        raise ConnectionError("Remote end closed connection without response")
      return "om_working"

    async def update_card(self, card_id, card):
      update_card_calls.append((card_id, card))
      return card_id

  class _OneToolThenAnswerAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        # Only ONE ProgressEvent — its _ensure_card fails. If the retry
        # only lived in subsequent ProgressEvents, this turn would
        # never recover. AnswerEvent's _update_working must pick it up.
        on_event(ProgressEvent(kind="tool", summary="Read", first=True))
        on_event(AnswerEvent("here is the answer"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _FlakyChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="hi", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ]
  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_OneToolThenAnswerAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  # Either the ProgressEvent's in-line retry or the AnswerEvent's
  # retry must have produced an update_card call. Before the fix the
  # ProgressEvent has nothing to retry off of (first=True triggers
  # _ensure_card directly, which fails and never gets a second
  # chance) and the AnswerEvent's `if not _turn_card_id: return`
  # short-circuit kills the AnswerEvent path too — so update_card
  # stays at zero.
  assert len(update_card_calls) >= 1, (
    f"AnswerEvent didn't recover the working card after _ensure_card "
    f"failure: send_card attempts={len(send_card_calls)}, "
    f"working_creates={_state['working_create_attempts']}, "
    f"update_card={len(update_card_calls)}"
  )


def test_turn_rolls_over_to_multiple_cards(tmp_path):
  """A long turn freezes the full active card as Earlier progress and
  continues on a new live card; only the last card becomes Done."""

  sent_cards: list[object] = []
  update_card_calls: list[tuple[str, object]] = []

  class _RolloverChannel(_FakeChannel):
    def __init__(self, chat_id):
      super().__init__(chat_id)
      self._done = False
      self._sent_prompt = False
      self._sent_exit = False
      self._messages = [
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test", sender_id="ou_user",
          message_id="om_msg", msg_type="text",
          text="do a long thing", create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1",
          chat_id="oc_test", sender_id="ou_user",
          message_id="om_exit", msg_type="text",
          text="/exit", create_time="2",
        ),
      ]

    async def receive(self, timeout=300):
      del timeout
      if not self._sent_prompt:
        self._sent_prompt = True
        return self._messages[0]
      if not self._sent_exit:
        for _ in range(100):
          if self._done:
            break
          await asyncio.sleep(0.01)
        self._sent_exit = True
        return self._messages[1]
      return None

    async def send_card(self, _chat_id, card):
      sent_cards.append(card)
      return f"om_card_{len(sent_cards)}"

    async def update_card(self, card_id, card):
      update_card_calls.append((card_id, card))
      if cards.is_done_card(card):
        self._done = True
      return card_id

  class _LongTurnAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))
        on_event(ProgressEvent(kind="tool", summary="Edit: b.py"))
        on_event(ProgressEvent(kind="tool", summary="Bash: pytest"))
        on_event(AnswerEvent("done"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _RolloverChannel("oc_test")

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_LongTurnAgent()), \
       mock.patch("nemo.agent.TURN_CARD_ROLLOVER_BYTE_LIMIT", 100), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  updated_cards = [card for (_mid, card) in update_card_calls]
  continued = [
    card for card in updated_cards
    if card.get("header", {}).get("title", {}).get("content", "").startswith(
      "Earlier progress")
  ]
  done = [card for card in updated_cards if cards.is_done_card(card)]
  assert continued, json.dumps(updated_cards, ensure_ascii=False)
  assert done, json.dumps(updated_cards, ensure_ascii=False)
  assert cards.is_done_card(update_card_calls[-1][1])


def test_compact_events_set_banner_not_thinking_steps(tmp_path):
  """CompactStartedEvent / CompactNoticeEvent surface as a banner on the
  working card, not as ThinkingSteps inside the collapsible thinking
  timeline.

  Before the refactor: compaction was appended to ``_turn_steps`` as
  ``ThinkingStep("compact", …)`` and got grouped into the collapsible
  thinking panel — so a 10–60s silent compaction was invisible until
  the user expanded thinking. After: the latest compact message lives
  in its own element AFTER the thinking panel and ``_turn_steps``
  carries no "compact" entries.

  Oracle: every update_card payload emitted during the turn must
  contain the compact-notice banner (grey markdown after the
  collapsible) and no ThinkingStep with the compact glyph inside the
  thinking panel.
  """
  from nemo.channel import IncomingMessage

  update_card_payloads: list[object] = []

  class _CapturingChannel(_FakeChannel):
    async def send_card(self, _chat_id, _card):
      return "om_working"

    async def update_card(self, card_id, card):
      update_card_payloads.append(card)
      return card_id

  class _CompactingAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        # first=True so the working card exists before the compact events
        # arrive — _update_working updates the existing card rather than
        # creating one mid-event.
        on_event(ProgressEvent(kind="tool", summary="Read", first=True))
        on_event(CompactStartedEvent(trigger="auto"))
        on_event(CompactNoticeEvent(
          trigger="auto", pre_tokens=180_000, post_tokens=60_000,
          duration_ms=15_000,
        ))
        on_event(AnswerEvent("after compact"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _CapturingChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="hi", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ]
  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_CompactingAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  # At least one update_card after CompactStartedEvent must carry the
  # grey banner. After CompactNoticeEvent it gets replaced with the
  # post-fact summary that mentions tokens or duration. The very last
  # working-phase update should carry the summary banner.
  # The working card is the entity card: it carries no header, and its
  # compaction info line is its own `compact` element AFTER the Thinking
  # panel (never inside the status element above it).
  working_updates = [
    c for c in update_card_payloads
    if any(el.get("element_id") == "status"
           for el in c.get("body", {}).get("elements", []))
  ]
  assert working_updates, "no working-phase card updates"
  banners_seen = []
  for card in working_updates:
    elements = card["body"]["elements"]
    timeline_idx = next(
      i for i, el in enumerate(elements)
      if el.get("element_id") == "timeline")
    for i, el in enumerate(elements):
      if el.get("element_id") == "status":
        assert "🗜" not in el.get("content", ""), (
          "compact notice leaked back into the status element above thinking"
        )
      if (el.get("element_id") == "compact"
          and "<font color='grey'>" in el.get("content", "")):
        assert i > timeline_idx, (
          "compact notice must sit after the Thinking panel"
        )
        banners_seen.append(el["content"])
  assert banners_seen, (
    f"no grey compact-notice banner in any of {len(working_updates)} "
    f"working_updates"
  )
  # Last banner is the post-fact summary — it must include either a
  # token count or a duration that came from CompactNoticeEvent.
  last_banner = banners_seen[-1]
  assert ("180" in last_banner or "60" in last_banner or "15" in last_banner), (
    f"last compact banner missing post-fact metadata: {last_banner!r}"
  )
  # No collapsible_thinking panel anywhere may contain the compaction
  # glyph — the banner must NOT also leak into the thinking timeline.
  for card in update_card_payloads:
    for el in card["body"]["elements"]:
      if el.get("tag") == "collapsible_panel":
        assert "🗜" not in repr(el), (
          f"compact glyph leaked into collapsible thinking: {el!r}"
        )


def test_compact_for_the_claude_agent_reaches_the_cli_verbatim(tmp_path):
  """`/compact` on the SDK `claude` agent is delivered as the exact bare
  command prompt (parent-quote tail stripped) so the CLI's native slash
  dispatcher handles it; the Done card uses the compact notice as its body."""
  prompts: list[str] = []
  cards: list[object] = []

  class _CompactAgent(_FakeAgent):
    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      def _emit():
        on_event(CompactStartedEvent(trigger="manual"))
        on_event(CompactNoticeEvent(
          trigger="manual", pre_tokens=120_000, post_tokens=4_000,
          duration_ms=1_500,
        ))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  class _CardChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(
          event_type="im.message.receive_v1", chat_id="oc_test",
          sender_id="ou_user", message_id="om_compact", msg_type="text",
          text="/compact\n\n(The user is replying to this earlier message: hi)",
          create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1", chat_id="oc_test",
          sender_id="ou_user", message_id="om_exit", msg_type="text",
          text="/exit", create_time="2",
        ),
      ])

    async def send_card(self, _chat_id, card):
      cards.append(card)
      return "om_card"

    async def update_card(self, card_id, card):
      cards.append(card)
      return card_id

  channel = _CardChannel()
  result, send_response = _run_loop(channel, _CompactAgent(), tmp_path)

  assert result == 0
  assert prompts == ["/compact"]
  send_response.assert_not_awaited()
  blob = json.dumps(cards, ensure_ascii=False)
  assert "上下文已手动压缩" in blob
  assert "120,000 → 4,000 tokens" in blob


def test_control_without_the_native_prompt_path_compact_is_refused(tmp_path):
  """Permanent control: turning off the native-passthrough seam restores the
  old static "only claude-cli" refusal and no turn runs."""
  prompts: list[str] = []

  class _Agent(_FakeAgent):
    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      return await super().run_turn(prompt, on_event)

  channel = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_compact", msg_type="text",
      text="/compact", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ])

  with mock.patch.object(
      nemo.commands, "_supports_native_prompt_command", return_value=False):
    result, send_response = _run_loop(channel, _Agent(), tmp_path)

  assert result == 0
  assert prompts == []
  sent = " ".join(str(c.args) for c in send_response.await_args_list)
  assert "only available with" in sent


def test_compact_during_a_turn_is_queued_not_steered(tmp_path):
  """A `/compact` sent while a turn runs must wait for the next turn — never
  be steered into the in-flight query as prose."""
  prompts: list[str] = []
  steered: list[str] = []
  ack_seen = asyncio.Event()
  turn2_done = asyncio.Event()

  class _SteeringAgent(_FakeAgent):
    def supports_steering(self):
      return True

    async def steer(self, text):
      steered.append(text)
      return True

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      if len(prompts) == 1:
        await asyncio.to_thread(lambda: on_event(
          ProgressEvent(kind="tool", summary="Read", first=True)))
        await ack_seen.wait()
        await asyncio.to_thread(lambda: on_event(DoneEvent(
          cost=0.0, usage={"input_tokens": 1})))
      else:
        await asyncio.to_thread(lambda: on_event(
          CompactNoticeEvent(
            trigger="manual", pre_tokens=50_000, post_tokens=2_000,
            duration_ms=800)))
        turn2_done.set()
        await asyncio.to_thread(lambda: on_event(DoneEvent(
          cost=0.0, usage={"input_tokens": 1})))
      return 0.0, {"input_tokens": 1}

  class _QueueChannel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [
        IncomingMessage(
          event_type="im.message.receive_v1", chat_id="oc_test",
          sender_id="ou_user", message_id="om_work", msg_type="text",
          text="work on it", create_time="1",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1", chat_id="oc_test",
          sender_id="ou_user", message_id="om_compact", msg_type="text",
          text="/compact", create_time="2",
        ),
        IncomingMessage(
          event_type="im.message.receive_v1", chat_id="oc_test",
          sender_id="ou_user", message_id="om_exit", msg_type="text",
          text="/exit", create_time="3",
        ),
      ])

    def push_back(self, message):
      self._messages.insert(0, message)

    async def receive(self, timeout=300):
      nxt = self._messages[0] if self._messages else None
      if nxt is not None and nxt.text == "/compact":
        await asyncio.sleep(0.05)
      if nxt is not None and nxt.text == "/exit":
        await turn2_done.wait()
      return await super().receive(timeout)

    async def add_reaction(self, message_id, emoji_type):
      if message_id == "om_compact" and emoji_type == "OneSecond":
        ack_seen.set()
      return "r_" + emoji_type.lower()

    async def send_card(self, _chat_id, _card):
      return "om_card"

    async def update_card(self, card_id, _card):
      return card_id

  channel = _QueueChannel()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_SteeringAgent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    result = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert result == 0
  assert steered == []
  assert prompts[:2] == ["work on it", "/compact"]


def _burst_progress_updates(tmp_path, progress_events: int) -> list:
  """Run one turn emitting ``progress_events`` progress events back to back.

  Returns every card payload sent/PATCHed during the turn.
  """
  payloads: list = []

  class _CapturingChannel(_FakeChannel):
    async def send_card(self, _chat_id, card):
      payloads.append(card)
      return "om_working"

    async def update_card(self, card_id, card):
      payloads.append(card)
      return card_id

  class _BusyAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        for i in range(progress_events):
          on_event(ProgressEvent(
            kind="tool", summary=f"Read {i}", first=(i == 0)))
        on_event(AnswerEvent("done reading"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _CapturingChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text", text="hi", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text", text="/exit", create_time="2",
    ),
  ]
  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_BusyAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))
  assert rc == 0
  return payloads


def _working_patch_count(payloads: list) -> int:
  """How many payloads are WORKING cards (drafts of the entity card).

  The entity working card is identified structurally — its addressable
  STATUS element — since it deliberately carries no header.
  """
  return sum(
    1 for c in payloads
    if any(el.get("element_id") == "status"
           for el in c.get("body", {}).get("elements", [])))


def test_progress_events_are_coalesced_into_few_working_patches(tmp_path):
  """A burst of progress events must NOT PATCH the working card once per
  event.

  Every tool/thinking step re-rendered the card, so one agentic turn issued
  many PATCHes per second. That burst is what tripped the edge (volc-dcdn
  403), which then blocked card edits for a minute and split the turn into
  five separate "Working…" cards (2026-11-15, oc_9d7ad8e2…). Coalescing is
  safe because the card is re-rendered from turn state: the next event
  carries the same, newer snapshot.
  """
  payloads = _burst_progress_updates(tmp_path, progress_events=30)
  working = _working_patch_count(payloads)
  # 1 forced (first event) + 1 coalesced pass + the forced answer refresh.
  assert working <= 4, f"{working} working-card PATCHes for 30 progress events"


def test_control_without_throttle_every_progress_event_patches(tmp_path):
  """Control for the coalescing test: with the throttle disabled the same
  turn PATCHes once per progress event. This pins that the test above is
  actually exercising the throttle (it FAILS if the interval is
  effectively ignored)."""
  with mock.patch.object(nemo.agent, "CARDKIT_PROGRESS_MIN_INTERVAL", 0.0):
    payloads = _burst_progress_updates(tmp_path, progress_events=30)
  assert _working_patch_count(payloads) >= 30


def test_stale_leak_notice_leaves_visible_breadcrumb(tmp_path):
  """SDK #788 recovery must NOT be silent: a StaleLeakNoticeEvent emitted
  mid-turn (right before the reconnect-with-resume) must surface as a
  visible breadcrumb in the turn card so the user can see what happened.
  """
  from nemo.channel import IncomingMessage
  from nemo.turn import StaleLeakNoticeEvent

  card_payloads: list[object] = []

  class _CapturingChannel(_FakeChannel):
    async def send_card(self, _chat_id, card):
      card_payloads.append(card)
      return "om_working"

    async def update_card(self, card_id, card):
      card_payloads.append(card)
      return card_id

  class _StaleLeakAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read", first=True))
        # Leak detected -> breadcrumb -> (reconnect+retry happens in the
        # reconnect layer; here we just continue with the recovered answer).
        on_event(StaleLeakNoticeEvent(task_id="task_abc123"))
        on_event(AnswerEvent("recovered answer"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))
      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _CapturingChannel("sl_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="sl_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="hi", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="sl_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ]
  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_StaleLeakAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("sl_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  assert any(
    "SDK #788" in repr(card) and "task_abc123" in repr(card)
    for card in card_payloads
  ), "stale-leak breadcrumb (SDK #788 + task id) not visible in any card"
  # Sanity: the StaleLeakNoticeEvent type itself is part of TurnEvent.
  assert StaleLeakNoticeEvent(task_id="x").task_id == "x"


# ---------------------------------------------------------------------------
# /btw — ephemeral side question delivery
# ---------------------------------------------------------------------------


class _FakeBtwChannel:
  def __init__(self):
    self.token = "tok"
    self.cards = []

  async def send_card(self, chat_id, card):
    self.cards.append((chat_id, card))
    return "msg-id"


class _FakeBtwAgent:
  def __init__(self, answer="", exc=None):
    self._answer = answer
    self._exc = exc
    self.calls = []

  async def side_question(self, question, sdk_session_id):
    self.calls.append((question, sdk_session_id))
    if self._exc is not None:
      raise self._exc
    return self._answer


def test_handle_btw_posts_ephemeral_card_without_db_record():
  """The answer card must NOT be persisted (no db arg is even threaded
  in) so it can never re-enter the agent-readable chat history."""
  from nemo.agent import _handle_btw

  ch = _FakeBtwChannel()
  ag = _FakeBtwAgent(answer="It was config.toml.")
  asyncio.run(_handle_btw(ch, "chat-1", ag, "live-sess", "which file?"))

  assert ag.calls == [("which file?", "live-sess")]
  assert len(ch.cards) == 1
  _chat, card = ch.cards[0]
  blob = repr(card)
  assert "It was config.toml." in blob
  assert "Ephemeral" in blob
  assert "btw" in blob


def test_handle_btw_unsupported_falls_back_to_note():
  from nemo.agent import _handle_btw

  ch = _FakeBtwChannel()
  ag = _FakeBtwAgent(answer="")  # adapter doesn't support side questions
  asyncio.run(_handle_btw(ch, "c", ag, "", "q"))

  assert len(ch.cards) == 1
  assert "isn't supported" in repr(ch.cards[0][1])


def test_handle_btw_swallows_adapter_exception():
  from nemo.agent import _handle_btw

  ch = _FakeBtwChannel()
  ag = _FakeBtwAgent(exc=RuntimeError("kaboom"))
  asyncio.run(_handle_btw(ch, "c", ag, "s", "q"))

  assert len(ch.cards) == 1
  assert "btw failed" in repr(ch.cards[0][1])


# ---------------------------------------------------------------------------
# /restart and /upgrade relaunch with a routable --model
# ---------------------------------------------------------------------------

def test_restart_model_arg_reverses_preset_remote_to_name():
  """Regression: a preset switch leaves `model` holding the resolved remote
  id (deepseek-v4-pro[1m]) and `_endpoint_key` the preset URL. /restart fed
  that remote id straight to --model, which startup can't resolve as a
  preset → no endpoint → every turn (and the forked /btw CLI) failed
  "model not found". The relaunch arg must reverse to the preset NAME."""
  arg = _restart_model_arg(
    "deepseek-v4-pro[1m]", "https://api.deepseek.com/anthropic", "claude")
  assert arg == "deepseek-v4-pro"


def test_restart_model_arg_passes_plain_default_model_through():
  """No preset active (default endpoint, empty key) → the plain model id is
  already a valid --model, pass it through untouched."""
  assert _restart_model_arg("claude-opus-4-7", "", "claude") == "claude-opus-4-7"


def _reverse_lookup_presets():
  """A controlled preset table for the reverse-resolution tests.

  Built through the real flattener, but from an inline schema instead of the
  machine's ``~/.nemo/models.json``: the two tests below used to read the live
  config, so they quietly changed meaning whenever that config moved and then
  failed on a provider-URL edit that had nothing to do with them
  (opencode.ai/zen/go → inference/anthropic, 2026-11-17). Two providers share
  the remote id ``deepseek-v4-flash`` — that is the case under test."""
  from nemo import presets as P
  return P._flatten_providers({
    "opencode-go": {
      "anthropic": {"baseURL": "https://opencode.ai/zen/go",
                    "apiKey": "sk-oc"},
      "agents": ["claude"],
      "models": {
        "oc-deepseek-v4-flash": {"anthropic": {"remote": "deepseek-v4-flash"}},
        "oc-deepseek-v4-pro": {"anthropic": {"remote": "deepseek-v4-pro"}},
      },
    },
    "deepseek": {
      "anthropic": {"baseURL": "https://api.deepseek.com/anthropic",
                    "apiKey": "sk-ds"},
      "agents": ["claude"],
      "models": {
        "deepseek-v4-flash": {},
        "deepseek-v4-pro": {"anthropic": {"remote": "deepseek-v4-pro[1m]"}},
      },
    },
  })


def test_display_model_reverses_shared_remote_to_distinct_preset_names():
  """The daemon's ``model`` is the resolved remote id, so oc-deepseek-v4-flash
  and official deepseek-v4-flash both hold ``deepseek-v4-flash``. The model
  tab must reverse-resolve via the endpoint URL so providers that share a
  remote id stay distinguishable."""
  presets = _reverse_lookup_presets()
  with mock.patch("nemo.presets.load_presets", return_value=presets):
    # opencode-go proxy → oc- prefix recovered
    assert _display_model(
      "deepseek-v4-flash", "https://opencode.ai/zen/go", "claude") \
      == "oc-deepseek-v4-flash"
    assert _display_model(
      "deepseek-v4-pro", "https://opencode.ai/zen/go", "claude") \
      == "oc-deepseek-v4-pro"
    # official DeepSeek endpoint → stays the plain name
    assert _display_model(
      "deepseek-v4-flash", "https://api.deepseek.com/anthropic", "claude") \
      == "deepseek-v4-flash"
    # [1m] context-length suffix is a remote-side detail, not user-facing
    assert _display_model(
      "deepseek-v4-pro[1m]", "https://api.deepseek.com/anthropic", "claude") \
      == "deepseek-v4-pro"


def test_display_model_passes_plain_default_model_through():
  """No preset active (default endpoint, empty key) → the raw model id is
  already what the user picked; pass it through untouched."""
  assert _display_model("claude-opus-4-7", "", "claude") == "claude-opus-4-7"


def test_ctx_model_holds_display_name_so_model_commands_distinguish(tmp_path):
  """Regression: `ctx.model` feeds the `/model` picker highlight, its
  fallback text, `/ping`, and `/cost`. It must hold the DISPLAY name
  (preset name recovered from the endpoint URL), not the shared resolved
  remote id — otherwise `oc-deepseek-v4-flash` and official
  `deepseek-v4-flash` both print `deepseek-v4-flash` and can't be told
  apart. After switching to each, `/ping` must show the distinct name."""
  import os as _os
  from nemo.channel import IncomingMessage

  send_spy = mock.AsyncMock()

  class _SpyAgent(_FakeAgent):
    def set_endpoint(self, endpoint):
      pass

  agent = _SpyAgent()
  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_to_oc", msg_type="text",
      text="/model oc-deepseek-v4-flash", create_time="1", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_ping_oc", msg_type="text",
      text="/ping", create_time="2",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_to_official", msg_type="text",
      text="/model deepseek-v4-flash", create_time="3", is_internal=True,
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_ping_official", msg_type="text",
      text="/ping", create_time="4",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="5",
    ),
  ])

  with mock.patch.dict(_os.environ, {
    "OPENCODE_GO_API_KEY": "sk-test-oc",
    "DEEPSEEK_API_KEY": "sk-test",
  }), \
       mock.patch("nemo.presets.load_presets",
                  return_value=_reverse_lookup_presets()), \
       mock.patch("nemo.agent.load_credentials", return_value={
         "app_id": "a", "app_secret": "s", "email": "u@e.com",
       }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=send_spy), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude")
    )
  assert rc == 0
  # `_send_response(channel, chat_id, text, db)` → text is args[2].
  pongs = [c.args[2] for c in send_spy.call_args_list if "Pong" in c.args[2]]
  assert len(pongs) == 2, pongs
  # After oc-deepseek-v4-flash → the oc- prefix is visible, so the
  # opencode-go provider is distinguishable from the official one.
  assert "oc-deepseek-v4-flash" in pongs[0], pongs[0]
  # After switching back to the official endpoint → plain name again.
  assert "deepseek-v4-flash" in pongs[1], pongs[1]
  assert "oc-" not in pongs[1], pongs[1]


# ---------------------------------------------------------------------------
# Stop/esc must interrupt the turn, never kill the daemon
# ---------------------------------------------------------------------------

class _InterruptAgent:
  """Mirrors ClaudeCodingAgent.interrupt → cancel() then client.interrupt()."""

  def __init__(self, raises: Exception | None = None):
    self._raises = raises

  async def interrupt(self) -> None:
    if self._raises is not None:
      raise self._raises


def test_interrupt_and_drain_swallows_turn_self_cancellation():
  """Regression for the oc_03b7c9b… daemon death: a Stop pressed while the
  turn was in a #788 stale-leak-resume reconnect made run_turn_with_reconnect
  raise CancelledError (it aborts the reconnect loop when _cancelled is set).
  The old `except Exception` couldn't catch CancelledError, so it bubbled to
  the loop-level `except asyncio.CancelledError` and shut the daemon down.
  The helper must swallow the turn task's own cancellation → 'aborted', and
  must NOT re-raise (which would propagate to the loop and stop the daemon)."""
  async def _scenario():
    async def _turn():
      raise asyncio.CancelledError("SDK turn cancelled")
    sdk_task = asyncio.ensure_future(_turn())
    return await _interrupt_and_drain(_InterruptAgent(), sdk_task, timeout=5)

  # Must return normally (not raise) — the daemon stays alive.
  assert asyncio.run(_scenario()) == "aborted"


def test_interrupt_and_drain_reports_clean_on_normal_finish():
  """Stop during an ordinary turn: client.interrupt() lets the turn end on
  its own, the task completes normally → 'clean', daemon lives."""
  async def _scenario():
    async def _turn():
      return (1.0, {})
    sdk_task = asyncio.ensure_future(_turn())
    return await _interrupt_and_drain(_InterruptAgent(), sdk_task, timeout=5)

  assert asyncio.run(_scenario()) == "clean"


def test_interrupt_and_drain_forces_cancel_when_interrupt_raises():
  """If interrupt() itself raises, the helper force-cancels the turn task
  and reports 'forced' — still no propagation that could kill the daemon."""
  async def _scenario():
    ev = asyncio.Event()

    async def _turn():
      await ev.wait()  # hang until force-cancelled

    sdk_task = asyncio.ensure_future(_turn())
    await asyncio.sleep(0)  # let the turn task start and block
    status = await _interrupt_and_drain(
      _InterruptAgent(raises=RuntimeError("boom")), sdk_task, timeout=5)
    try:
      await sdk_task
    except asyncio.CancelledError:
      pass
    return status

  assert asyncio.run(_scenario()) == "forced"


def _recall_creds():
  return {"app_id": "app_id", "app_secret": "app_secret",
          "email": "user@example.com"}


class _RecallReplayChannel(_QueuedChannel):
  """Records (without replaying) push_back'd messages and update_card calls,
  so a recall submit can be asserted without spinning the injected turn."""

  def __init__(self, *a, **kw):
    super().__init__(*a, **kw)
    self.pushed = []
    self.update_card_calls = []

  def push_back(self, message):
    self.pushed.append(message)

  async def update_card(self, card_id, card):
    self.update_card_calls.append((card_id, card))
    return card_id


def _recall_submit_msgs(uuid):
  return [
    IncomingMessage(
      event_type="card.action.trigger", chat_id="oc_test",
      operator_id="ou_user", sender_id="ou_user",
      message_id="om_session_picker",
      action_value={"action": f"session_recall:{uuid}", "chat_id": "oc_test"},
      create_time="1"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2"),
  ]


def _run_recall_loop(tmp_path, agent, queued):
  with mock.patch.dict(os.environ, {"HOME": str(tmp_path / "home")}), \
       mock.patch("nemo.agent.load_credentials", return_value=_recall_creds()), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    return asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude"))


def _picker_info(uuid, mtime, first, recent=None):
  from nemo import sessions
  return sessions.SessionInfo(
    uuid=uuid, agent="claude", path=f"/{uuid}.jsonl", mtime=mtime,
    first_user_text=first, model="claude-opus-4-7",
    last_user_texts=recent or [])


def test_session_picker_surfaces_recent_prompts_and_filters_synthetic():
  from nemo import sessions
  # A session that opened with a bare "hi" but whose recent turns carry the
  # real topic must still be recognisable from the picker preview.
  tv = _picker_info("aaaa1111", 100.0, "hi",
                    recent=["hi", "看一下这个电视怎么样", "T7L Ultra 有低反膜吗"])
  # A throwaway recall-digest sub-session must be filtered out entirely.
  digest = _picker_info(
    "bbbb2222", 200.0, sessions.DIGEST_TASK_INTRO + "\n\n  /x.jsonl")
  with mock.patch("nemo.sessions.list_sessions",
                  return_value=[digest, tv]):
    options = _session_picker_options("/proj")
  assert [uuid for _desc, uuid in options] == ["aaaa1111"]
  desc = options[0][0]
  assert "hi" in desc  # first prompt still shown
  assert "T7L Ultra 有低反膜吗" in desc  # most recent topic surfaced


def test_session_picker_respects_limit_after_filtering():
  # 20 real sessions + interleaved synthetic ones: the cap applies to the
  # recallable set, so the picker yields exactly _SESSION_PICKER_LIMIT reals.
  from nemo import sessions
  infos = []
  for i in range(25):
    infos.append(_picker_info(f"real{i:04d}", float(1000 - i), f"prompt {i}"))
    infos.append(_picker_info(
      f"syn{i:04d}", float(1000 - i) + 0.5,
      sessions.RECALL_PROMPT_PREFIX + "x"))
  with mock.patch("nemo.sessions.list_sessions", return_value=infos):
    options = _session_picker_options("/proj")
  assert len(options) == _SESSION_PICKER_LIMIT
  assert all(uuid.startswith("real") for _d, uuid in options)


def test_session_picker_query_filters_by_conversation_messages(tmp_path):
  """`/session recall <keyword>` narrows the picker by message content."""
  from nemo import sessions
  hit = tmp_path / "hit.jsonl"
  hit.write_text('{"type":"user","message":{"content":"the parser crashed"}}\n')
  miss = tmp_path / "miss.jsonl"
  miss.write_text('{"type":"user","message":{"content":"unrelated"}}\n')
  infos = [
    sessions.SessionInfo(uuid="aaaa1111", agent="claude", path=str(hit),
                         mtime=200.0, first_user_text="the parser crashed",
                         model="m"),
    sessions.SessionInfo(uuid="bbbb2222", agent="claude", path=str(miss),
                         mtime=100.0, first_user_text="unrelated", model="m"),
  ]
  with mock.patch("nemo.sessions.list_sessions", return_value=infos):
    assert [u for _d, u in _session_picker_options("/proj", "", "CRASHED")] == [
      "aaaa1111"]
    # No query → unfiltered.
    assert len(_session_picker_options("/proj")) == 2


def test_session_recall_keyword_sends_filtered_picker(tmp_path):
  """A keyword matches conversation messages and ignores tool results."""
  from nemo import sessions

  hit = tmp_path / "hit.jsonl"
  hit.write_text('{"type":"user","message":{"content":"fix the parser"}}\n')
  miss = tmp_path / "miss.jsonl"
  miss.write_text(
    '{"type":"user","message":{"content":"buy a tv"}}\n'
    '{"type":"user","message":{"content":[{"type":"tool_result",'
    '"tool_use_id":"tool_1","content":"parser log"}]}}\n')
  infos = [
    sessions.SessionInfo(
      uuid="01fe69c7-5793-4ad7-9ba6-7d1aa1e01f90", agent="claude",
      path=str(hit), mtime=hit.stat().st_mtime,
      first_user_text="fix the parser", model="m"),
    sessions.SessionInfo(
      uuid="02aa11b2-5793-4ad7-9ba6-7d1aa1e01f91", agent="claude",
      path=str(miss), mtime=miss.stat().st_mtime,
      first_user_text="buy a tv", model="m"),
  ]

  sent_cards = []

  class _CardChannel(_RecallReplayChannel):
    async def send_card(self, chat_id, card):
      sent_cards.append(card)
      return "om_picker_sent"

  agent = _FakeAgent()
  queued = _CardChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om1", msg_type="text",
      text="/session recall parser", create_time="1"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2"),
  ])

  with mock.patch("nemo.sessions.list_sessions", return_value=infos):
    rc = _run_recall_loop(tmp_path, agent, queued)

  assert rc == 0
  # No recall turn was injected — the keyword only narrowed the picker.
  assert not queued.pushed, queued.pushed
  import json as _json
  picker = next(
    (c for c in sent_cards
     if c.get("header", {}).get("title", {}).get("content") == "Recall Session"),
    None)
  assert picker is not None, sent_cards
  blob = _json.dumps(picker, ensure_ascii=False)
  assert "session_recall:01fe69c7-5793-4ad7-9ba6-7d1aa1e01f90" in blob
  assert "02aa11b2" not in blob
  assert "parser" in blob


def test_session_picker_submit_recalls_with_digest(tmp_path):
  """Submitting the /session recall picker fires a card.action.trigger with
  action='session_recall:<uuid>'. The daemon must run the digest sub-session,
  inject ONLY the compact summary (+ a pointer to the transcript) into the
  live agent's context, and lock the picker card."""
  from nemo import sessions

  transcript = tmp_path / "rollout.jsonl"
  transcript.write_text(
    '{"type":"user","message":{"role":"user","content":"hi"}}\n')
  uuid = "01fe69c7-5793-4ad7-9ba6-7d1aa1e01f90"
  info = sessions.SessionInfo(
    uuid=uuid, agent="claude", path=str(transcript),
    mtime=transcript.stat().st_mtime, first_user_text="hi",
    model="claude-opus-4-7")

  class _DigestAgent(_FakeAgent):
    def __init__(self):
      super().__init__()
      self.digest_calls = []

    async def digest_transcript(self, path, fmt_hint):
      self.digest_calls.append((path, fmt_hint))
      return "### Working on\n- fixing the parser"

  agent = _DigestAgent()
  queued = _RecallReplayChannel("oc_test", _recall_submit_msgs(uuid))

  with mock.patch("nemo.sessions.list_sessions", return_value=[info]):
    rc = _run_recall_loop(tmp_path, agent, queued)

  assert rc == 0
  assert agent.digest_calls == [(str(transcript), mock.ANY)]
  assert queued.pushed, "recall must inject an internal turn"
  injected = queued.pushed[0]
  assert injected.is_internal
  assert injected.text.startswith(_RECALL_PROMPT_PREFIX)
  # The compact summary is carried in (NOT raw JSONL), plus the on-demand
  # read pointer to the transcript path.
  assert "### Working on" in injected.text
  assert str(transcript) in injected.text
  # And the picker card is locked to a no-form confirmation.
  locks = [c for c in queued.update_card_calls if c[0] == "om_session_picker"]
  assert locks, queued.update_card_calls
  import json as _json
  assert "select_static" not in _json.dumps(locks[-1][1], ensure_ascii=False)


def test_session_recall_falls_back_to_inline_when_no_digest(tmp_path):
  """When the agent can't digest (returns ""), recall falls back to handing
  the live agent the path to read itself — the original behavior."""
  from nemo import sessions

  transcript = tmp_path / "rollout.jsonl"
  transcript.write_text(
    '{"type":"user","message":{"role":"user","content":"hi"}}\n')
  uuid = "01fe69c7-5793-4ad7-9ba6-7d1aa1e01f90"
  info = sessions.SessionInfo(
    uuid=uuid, agent="claude", path=str(transcript),
    mtime=transcript.stat().st_mtime, first_user_text="hi", model="m")

  class _NoDigestAgent(_FakeAgent):
    async def digest_transcript(self, path, fmt_hint):
      return ""

  agent = _NoDigestAgent()
  queued = _RecallReplayChannel("oc_test", _recall_submit_msgs(uuid))

  with mock.patch("nemo.sessions.list_sessions", return_value=[info]):
    rc = _run_recall_loop(tmp_path, agent, queued)

  assert rc == 0
  assert queued.pushed
  injected = queued.pushed[0]
  assert injected.text.startswith(_RECALL_PROMPT_PREFIX)
  assert str(transcript) in injected.text
  # Inline prompt tells the agent to read the file itself.
  assert "Use your Read tool" in injected.text
  assert "### Working on" not in injected.text


def test_session_picker_no_arg_sends_picker_card(tmp_path):
  """`/session recall` with no uuid emits the dropdown picker card."""
  from nemo import sessions

  transcript = tmp_path / "rollout.jsonl"
  transcript.write_text(
    '{"type":"user","message":{"role":"user","content":"hi"}}\n')
  info = sessions.SessionInfo(
    uuid="01fe69c7-5793-4ad7-9ba6-7d1aa1e01f90", agent="claude",
    path=str(transcript), mtime=transcript.stat().st_mtime,
    first_user_text="fix the bug", model="m")

  sent_cards = []

  class _CardChannel(_RecallReplayChannel):
    async def send_card(self, chat_id, card):
      sent_cards.append(card)
      return "om_picker_sent"

  agent = _FakeAgent()
  queued = _CardChannel("oc_test", [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om1", msg_type="text",
      text="/session recall", create_time="1"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2"),
  ])

  with mock.patch("nemo.sessions.list_sessions", return_value=[info]):
    rc = _run_recall_loop(tmp_path, agent, queued)

  assert rc == 0
  import json as _json
  picker = next(
    (c for c in sent_cards
     if c.get("header", {}).get("title", {}).get("content") == "Recall Session"),
    None)
  assert picker is not None, sent_cards
  blob = _json.dumps(picker, ensure_ascii=False)
  # Per-session Recall button carrying the uuid discriminator; the full
  # first-prompt preview is shown (radio-style rows, no dropdown/form).
  assert "session_recall:01fe69c7-5793-4ad7-9ba6-7d1aa1e01f90" in blob
  assert "fix the bug" in blob
  assert "select_static" not in blob


# ---------------------------------------------------------------------------
# Lark-free integration: real claude-cli adapter through the real main_loop.
#
# The full daemon e2e (scripts/e2e_test.py) needs Lark (the daemon is a Lark
# bot — preflight token, group, cards). But the adapter is channel-agnostic, so
# we exercise the WHOLE turn path (run_turn → on_event → card rendering →
# session store) with a fake channel + fake DB and NO Lark. Gated behind
# NEMO_REAL_SDK=1 because it spawns the real claude CLI and bills a real turn.
# ---------------------------------------------------------------------------

class _RecordingDB(_FakeDB):
  def __init__(self, _project_dir):
    super().__init__(_project_dir)
    self.stored_sessions = []

  def set_sdk_session_id(self, _chat_id, sdk_session_id, _agent, _endpoint_key=""):
    self.stored_sessions.append(sdk_session_id)


class _CapturingChannel(_FakeChannel):
  """Fake channel: feeds one real prompt, then holds /exit until the turn's
  answer is actually rendered (a real turn takes seconds, so returning /exit
  eagerly would stop the loop mid-turn). Records cards/texts."""
  def __init__(self, _chat_id):
    super().__init__(_chat_id)
    self.cards = []
    self.texts = []
    self.prompt = ""
    self._sent_prompt = False
    self._exited = False
    self._answered = False

  def _msg(self, text, mid):
    from nemo.channel import IncomingMessage
    return IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id=mid, msg_type="text",
      text=text, create_time="1")

  async def receive(self, timeout=300):
    del timeout
    if not self._sent_prompt:
      self._sent_prompt = True
      return self._msg(self.prompt, "om_prompt")
    if not self._exited:
      # Wait for the turn to render an answer before ending the loop.
      for _ in range(300):  # up to ~60s
        if self._answered:
          break
        await asyncio.sleep(0.2)
      self._exited = True
      return self._msg("/exit", "om_exit")
    return None

  async def send_card(self, chat_id, card):
    self.cards.append(card)
    return f"om_card_{len(self.cards)}"

  async def update_card(self, message_id, card):
    self.cards.append(card)
    return message_id

  async def send_text(self, chat_id, text):
    self.texts.append(text)
    if text.strip():
      self._answered = True   # the turn's answer reached the channel
    return f"om_text_{len(self.texts)}"


@pytest.mark.realsdk
@pytest.mark.skipif(
  os.environ.get("NEMO_REAL_SDK") != "1",
  reason="real-SDK integration: set NEMO_REAL_SDK=1 (needs claude CLI + auth)",
)
def test_claude_cli_turn_through_main_loop_no_lark(tmp_path):
  """One real claude-cli turn driven through the real orchestration, Lark-free:
  asserts the answer reaches the channel and the session id is persisted."""
  import subprocess
  from nemo import fork_workspace
  from nemo.claude_cli_agent import ClaudeCliCodingAgent
  # Scrub the caller-imposed repo: under `git commit`'s hook (a worktree
  # commit also exports GIT_DIR) this `init` would re-init the OUTER repo.
  subprocess.run(["git", "init", "-q"], cwd=str(tmp_path),
                 env=fork_workspace._git_env())  # real project dir
  marker = "pineapple7392"
  db = _RecordingDB(str(tmp_path))
  channel = _CapturingChannel("oc_test")
  channel.prompt = f"Reply with exactly this token and nothing else: {marker}"

  def _build(*_a, **_k):
    return ClaudeCliCodingAgent(
      {}, "oc_test", db, channel, permission_mode="bypassPermissions")

  with mock.patch("nemo.agent.load_credentials", return_value={
        "app_id": "a", "app_secret": "s", "email": "u@example.com"}), \
       mock.patch("nemo.agent.Database", return_value=db), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", side_effect=_build), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop(
      "oc_test", str(tmp_path),
      os.environ.get("NEMO_REAL_SDK_MODEL", "claude-haiku-4-5"),
      agent="claude-cli"))

  assert rc == 0
  rendered = " ".join(_card_json(c) for c in channel.cards) + " ".join(channel.texts)
  assert marker in rendered, f"answer not rendered to channel; got: {rendered[:300]}"
  # Session id persisted for cross-restart resume.
  assert any(s for s in db.stored_sessions), "no sdk session id stored"


def _card_json(card):
  import json
  try:
    return json.dumps(card, ensure_ascii=False)
  except Exception:
    return str(card)


# ---------------------------------------------------------------------------
# Idle notifications: between-turn background-task completions
#
# A task notification the CLI surfaces between turns used to dead-end in a
# "✅ 后台任务完成" card that nothing acted on. It is now re-queued into the
# channel as an internal message so the main loop runs a real turn.
# ---------------------------------------------------------------------------


class _IdleCaptureChannel(_FakeChannel):
  """Records push_back'd messages, sent cards and card edits."""

  def __init__(self, _chat_id):
    super().__init__(_chat_id)
    self.pushed: list[IncomingMessage] = []
    self.sent_cards: list[tuple[str, object]] = []
    self.updated_cards: list[tuple[str, object]] = []

  def push_back(self, message):
    self.pushed.append(message)

  async def send_card(self, chat_id, card):
    self.sent_cards.append((chat_id, card))
    return f"om_idle{len(self.sent_cards)}"

  async def update_card(self, message_id, card):
    self.updated_cards.append((message_id, card))
    return message_id


def _run_idle_notifier(
  events, then=None, monitors=None, cleared=None, announced=None,
):
  """Drive ``_idle_notifier_for`` over ``events`` on a real loop."""
  async def _main():
    channel = _IdleCaptureChannel("oc_test")
    budget = IdleTurnBudget()
    registry = monitors if monitors is not None else MonitorCards()
    cleared_tasks: list[str] = []
    announced_events: list[object] = []
    pending: set[asyncio.Task[None]] = set()
    notify = _idle_notifier_for(
      channel, "oc_test", budget, pending, asyncio.get_running_loop(),
      registry, cleared_tasks.append, announced_events.append)
    for event in [*events, *(then or [])]:
      notify(event)
      # Let the call_soon_threadsafe'd handler run on this loop.
      for _ in range(3):
        await asyncio.sleep(0)
    if pending:
      await asyncio.gather(*list(pending))
    if cleared is not None:
      cleared.extend(cleared_tasks)
    if announced is not None:
      announced.extend(announced_events)
    return channel, budget

  return asyncio.run(_main())


def _idle_title(card):
  return card["header"]["title"]["content"]


def test_idle_task_done_is_queued_as_an_internal_turn():
  channel, budget = _run_idle_notifier([
    BackgroundTaskDoneEvent(
      task_id="bl6kcn8f2abc", status="completed",
      summary='Monitor "aligned re-verify" stream ended',
      output_file="/tmp/tasks/bl6kcn8f2.output"),
  ])

  assert len(channel.pushed) == 1
  message = channel.pushed[0]
  assert message.is_internal is True
  assert message.chat_id == "oc_test"
  assert message.sender_id == ""
  assert message.text.startswith(_IDLE_PROMPT_PREFIX)
  assert "bl6kcn8f2abc" in message.text
  assert "completed" in message.text
  assert 'Monitor "aligned re-verify" stream ended' in message.text
  assert "/tmp/tasks/bl6kcn8f2.output" in message.text
  # The turn it starts owns the follow-up card — no standalone duplicate.
  assert channel.sent_cards == []
  assert budget.consecutive == 1


def test_idle_auto_turns_are_capped_then_fall_back_to_a_card():
  events = [
    BackgroundTaskDoneEvent(task_id=f"task{i}", status="completed")
    for i in range(MAX_IDLE_AUTO_TURNS + 2)
  ]
  channel, budget = _run_idle_notifier(events)

  assert budget.consecutive == MAX_IDLE_AUTO_TURNS
  assert len(channel.pushed) == MAX_IDLE_AUTO_TURNS
  assert len(channel.sent_cards) == 2
  # The fallback card says why nothing followed the notification.
  assert "暂停自动响应" in json.dumps(
    channel.sent_cards[0][1], ensure_ascii=False)


def test_idle_budget_card_title_reflects_task_status():
  # Regression: every status used to render as "✅ 后台任务完成", so a stopped
  # or failed task read as a success.
  for status, title in [
      ("completed", "✅ 后台任务完成"),
      ("failed", "❌ 后台任务失败"),
      ("stopped", "⏹ 后台任务已停止"),
      ("", "🔔 后台任务通知"),
  ]:
    card = _idle_budget_card(
      BackgroundTaskDoneEvent(task_id="t", status=status), IdleTurnBudget())
    assert _idle_title(card) == title, status


def _armed_monitor(monitors, task_id, title="👀 watch"):
  """Register the marker card the Monitor's own turn would have created."""
  msg_id = f"om_marker_{task_id}"
  monitors.register(
    task_id, msg_id, title, "每 5 分钟检查一次", [f"task {task_id}"])
  return msg_id


def test_idle_spontaneous_turn_lands_on_its_monitors_card():
  # BackgroundTurnDoneEvent already carries the CLI's finished answer —
  # re-prompting would only duplicate it, and it must not eat the budget.
  monitors = MonitorCards()
  marker = _armed_monitor(monitors, "bmon1")
  channel, budget = _run_idle_notifier(
    [BackgroundTurnDoneEvent(text="done!", cost=0.02)], monitors=monitors)

  assert channel.pushed == []
  assert channel.sent_cards == []
  msg_id, card = channel.updated_cards[-1]
  assert msg_id == marker
  assert _card_blocks(card)[-1] == "done!"
  assert budget.consecutive == 0


def test_a_watch_armed_by_a_cli_run_turn_is_announced_from_idle():
  """TaskStarted surfaced between turns must reach the announce path.

    The CLI runs the wrap-up turn after a notification itself, so a Monitor
    armed THERE is only ever visible to the drainer. If the notifier drops
    TaskStarted, the watch owns no marker card and every report it produces
    is unattributable — the red "无法归属" card, once a minute, for the whole
    run (2026-10-30, oc_956058b1…).
  """
  announced: list[object] = []
  _run_idle_notifier(
    [TaskStartedEvent(
      task_id="bs35tlysg", description="classify 延迟 benchmark（server 模式）",
      task_type="local_bash", tool_name="Monitor", command="sleep 60",
      timeout_ms=600000)],
    announced=announced)

  assert len(announced) == 1
  assert announced[0].task_id == "bs35tlysg"
  assert announced[0].tool_name == "Monitor"


def test_control_without_the_idle_branch_the_arming_never_reaches_the_host():
  """Permanent control: the TaskStarted branch is what makes it arrive.

    Patching the branch out of ``_handle_idle_event`` must leave the notifier
    silent for an arming — otherwise the test above would pass even with the
    bug (a notifier that drops the event) still in place.
  """
  announced: list[object] = []
  with mock.patch("nemo.agent._IDLE_SURFACED_EVENTS",
                  (BackgroundTaskDoneEvent, BackgroundTurnDoneEvent)):
    _run_idle_notifier(
      [TaskStartedEvent(
        task_id="bs35tlysg", description="classify", task_type="local_bash",
        tool_name="Monitor", command="sleep 60", timeout_ms=600000)],
      announced=announced)

  assert announced == []


def test_an_unattributable_report_posts_a_red_error_card(caplog):
  # There is no generic "🔔 后台自动响应" fallback any more: a report that
  # cannot find its watch's card is a real disagreement between the SDK and
  # the card registry, and covering it with a card is what hid the bug. The
  # report is still dropped, but the FAULT is shown in the chat — a log line
  # alone is invisible to the person reading the conversation.
  from nemo.agent import log as agent_log
  caplog.set_level("ERROR", logger=agent_log.name)
  channel, _budget = _run_idle_notifier([
    BackgroundTurnDoneEvent(text="nobody owns me", task_id="bunknown"),
  ])

  # The report did NOT land on any Monitor card…
  assert channel.updated_cards == []
  assert any(
    rec.levelname == "ERROR" and "no card to land on" in rec.getMessage()
    for rec in caplog.records)

  # …and what the chat gets is a RED error card, not a bell.
  (chat_id, card), = channel.sent_cards
  assert chat_id == "oc_test"
  assert _idle_title(card) == "❌ 后台报告无法归属"
  assert card["header"]["template"] == "red"
  body = " ".join(_card_blocks(card))
  assert "bunknown" in body
  assert "nobody owns me" in body


def _card_blocks(card):
  """Markdown body sections, excluding the grey footer (``text_size``)."""
  return [
    e["content"] for e in card["body"]["elements"]
    if e["tag"] == "markdown" and "text_size" not in e
  ]


def _card_footer(card):
  for element in card["body"]["elements"]:
    if element.get("text_size"):
      return element["content"]
  return ""


def test_consecutive_fires_of_one_monitor_append_to_the_same_card():
  # A watch that fires every few minutes used to post a fresh 🔔 card each
  # time, burying the conversation. Fires of the SAME task now accumulate into
  # one card — and earlier bodies are KEPT, because each answers a different
  # moment.
  monitors = MonitorCards()
  marker = _armed_monitor(monitors, "bmon1")
  channel, _budget = _run_idle_notifier([
    BackgroundTurnDoneEvent(text="first check: all green", task_id="bmon1"),
    BackgroundTurnDoneEvent(text="second check: one failure", task_id="bmon1"),
  ], monitors=monitors)

  assert channel.sent_cards == []
  assert len(channel.updated_cards) == 2
  msg_id, card = channel.updated_cards[-1]
  # Every edit targets the card the watch's own turn created.
  assert msg_id == marker
  assert _card_blocks(card)[-2:] == [
    "first check: all green", "second check: one failure",
  ]
  # Sections are visually separated so two answers don't run together.
  assert {"tag": "hr"} in card["body"]["elements"]


def test_a_card_in_between_does_not_break_a_monitors_card():
  # Merging keys off the Monitor's identity, NOT off "is this the previous
  # message": fires are minutes apart and anything may land in between (here
  # another watch's card), yet the next report still belongs on its own card.
  monitors = MonitorCards()
  marker = _armed_monitor(monitors, "bmon1")
  _armed_monitor(monitors, "bmon2")
  channel, _budget = _run_idle_notifier([
    BackgroundTurnDoneEvent(text="first", task_id="bmon1"),
    BackgroundTurnDoneEvent(text="other watch", task_id="bmon2"),
    BackgroundTurnDoneEvent(text="second", task_id="bmon1"),
  ], monitors=monitors)

  assert channel.sent_cards == []
  msg_id, card = channel.updated_cards[-1]
  assert msg_id == marker
  assert _card_blocks(card)[-2:] == ["first", "second"]


def test_a_fire_without_a_task_id_lands_on_the_only_live_watch():
  # A Monitor fire reaches Nemo as a plain spontaneous turn with NO task id
  # (the SDK stream carries none — verified from a live run 2026-10-29). With
  # exactly one watch live the report can only be its, so it still appends to
  # that card instead of posting a card per report.
  monitors = MonitorCards()
  marker = _armed_monitor(monitors, "bmon1")
  channel, _budget = _run_idle_notifier(
    [BackgroundTurnDoneEvent(text="REPORT_1", task_id="bmon1")],
    then=[BackgroundTurnDoneEvent(text="REPORT_2", task_id="")],
    monitors=monitors,
  )

  assert channel.sent_cards == []
  msg_id, card = channel.updated_cards[-1]
  assert msg_id == marker
  assert _card_blocks(card)[-2:] == ["REPORT_1", "REPORT_2"]


def test_control_without_the_registry_no_report_reaches_its_card():
  """The registry is what routes a report: disable it and the watch is silent.

  The reports do not disappear quietly either — each is a fault the chat is
  told about on a red card.
  """
  monitors = MonitorCards()
  _armed_monitor(monitors, "bmon1")
  with mock.patch.object(MonitorCards, "get", return_value=None):
    channel, _budget = _run_idle_notifier([
      BackgroundTurnDoneEvent(text="first", task_id="bmon1"),
      BackgroundTurnDoneEvent(text="second", task_id="bmon1"),
    ], monitors=monitors)

  assert channel.updated_cards == []
  assert [_idle_title(card) for _chat, card in channel.sent_cards] == [
    "❌ 后台报告无法归属", "❌ 后台报告无法归属",
  ]


def test_background_cards_from_different_tasks_do_not_merge():
  monitors = MonitorCards()
  first = _armed_monitor(monitors, "bmon1")
  second = _armed_monitor(monitors, "bmon2")
  channel, _budget = _run_idle_notifier([
    BackgroundTurnDoneEvent(text="from monitor", task_id="bmon1"),
    BackgroundTurnDoneEvent(text="from another", task_id="bmon2"),
  ], monitors=monitors)

  assert channel.sent_cards == []
  assert [mid for mid, _card in channel.updated_cards] == [first, second]
  assert [_card_blocks(c)[-1] for _mid, c in channel.updated_cards] == [
    "from monitor", "from another",
  ]


def test_a_finished_monitor_keeps_its_wrap_up_on_the_same_card():
  # Ending a watch makes the CLI run one last turn for the model to wrap up,
  # and that answer comes tagged with the (now dead) task id. Dropping the
  # entry sent it down the fallback path — a stray 🔔 card — and re-registered
  # a dead watch, which then blocked attribution of the NEXT real fire too
  # (2026-10-29, oc_956058b1…: 4 good appends, a stop, then bell cards).
  monitors = MonitorCards()
  marker = _armed_monitor(monitors, "bmon1")
  cleared: list[str] = []
  channel, _budget = _run_idle_notifier([
    BackgroundTurnDoneEvent(text="first", task_id="bmon1"),
    BackgroundTaskDoneEvent(task_id="bmon1", status="completed"),
    BackgroundTurnDoneEvent(text="after", task_id="bmon1"),
  ], monitors=monitors, cleared=cleared)
  # The persisted record is cleared, so a restart does not announce a watch
  # that already ended. This used to raise NameError (``db`` is a main_loop
  # local, the notifier is module-level) and silently skip the cleanup.
  assert cleared == ["bmon1"]

  # The dead card is closed out (a stopped watch must not look live)…
  closed_id, closed = channel.updated_cards[1]
  assert closed_id == marker
  assert "✅ 已结束" in _card_footer(closed)
  assert closed["header"]["template"] == "grey"
  # …and the wrap-up still lands on THAT card, not a second one.
  assert channel.sent_cards == []
  last_id, last = channel.updated_cards[-1]
  assert last_id == marker
  assert _card_blocks(last)[-1] == "after"
  assert "✅ 已结束" in _card_footer(last)


def test_an_ended_monitor_is_not_counted_as_live():
  # Attribution asks "is there exactly ONE live watch?". An ended watch still
  # holds its card so wrap-up text can land on it, but it must not compete.
  monitors = MonitorCards()
  monitors.register("blive", "om_live", "👀 live", "", ["task blive"])
  monitors.register("bdead", "om_dead", "👀 dead", "", ["task bdead"])
  monitors.mark_ended("bdead", "stopped")

  assert monitors.sole_live_task_id() == "blive"
  assert monitors.get("bdead") is not None


def test_ended_monitor_cards_are_pruned_oldest_first():
  from nemo.agent import MAX_ENDED_MONITOR_CARDS
  monitors = MonitorCards()
  for i in range(MAX_ENDED_MONITOR_CARDS + 3):
    monitors.register(f"b{i}", f"om_{i}", f"👀 {i}", "", [f"task b{i}"])
    monitors.mark_ended(f"b{i}", "completed")

  assert monitors.get("b0") is None
  assert monitors.get(f"b{MAX_ENDED_MONITOR_CARDS + 2}") is not None


def test_a_wrap_up_for_a_watch_armed_before_a_restart_is_dropped(caplog):
  # A watch armed by a PREVIOUS daemon has no card in this process, so its
  # wrap-up cannot land anywhere — and it must not be invented into a card.
  # That is the *explained* case, so it is not an error: nothing here is a
  # mistake, the watch simply predates this process.
  from nemo.agent import log as agent_log
  caplog.set_level("ERROR", logger=agent_log.name)
  monitors = MonitorCards()
  channel, _budget = _run_idle_notifier([
    BackgroundTaskDoneEvent(task_id="bold1", status="stopped"),
    BackgroundTurnDoneEvent(text="watch over", task_id="bold1"),
  ], monitors=monitors)

  assert channel.sent_cards == []
  assert caplog.records == []
  # Nor does the dead task come back as a live watch worth attributing to.
  assert monitors.get("bold1") is None
  assert monitors.sole_live_task_id() == ""


def test_control_a_dead_watch_card_keeps_looking_live():
  """Permanent control for the idle-path close.

  With ``_close_monitor_card`` reduced to the pre-fix behaviour (forget the
  entry, never PATCH), a watch that ends BETWEEN turns is retired silently —
  its card still says "已挂上，有结果会自动汇报" and reads exactly like the
  live watch the model re-armed right after it (2026-10-29, oc_956058b1…:
  e2e MM06 caught precisely this).
  """
  async def _forget_only(channel, monitors, task_id, status):
    del channel, status
    monitors.forget(task_id)

  # An armed watch (its 👀 card registered in an earlier turn) ends between
  # turns — the exact path e2e MM06 exercises.
  monitors = MonitorCards()
  monitors.register(
    "bmon1", "om_marker", "👀 v7 collect LoRA 训练进度",
    "每 5 分钟检查一次", ["task bmon1"])
  with mock.patch("nemo.agent._close_monitor_card", _forget_only):
    channel, _budget = _run_idle_notifier(
      [BackgroundTaskDoneEvent(task_id="bmon1", status="completed")],
      monitors=monitors)

  # The card is never told: it keeps reading as an armed watch.
  assert channel.updated_cards == []
  assert monitors.get("bmon1") is None


def test_a_full_monitor_card_continues_on_a_new_one():
  # A full card is never truncated: it is frozen ("续卡见下一张") and the next
  # report opens part 2, exactly like a rolled-over Working card. Nothing the
  # user was shown disappears.
  monitors = MonitorCards()
  _armed_monitor(monitors, "bmon1", title="👀 v8 训练 + ckpt150 评估")
  # The marker card is already ~400 bytes; 650 fits one 120-char report and
  # forces the second one over.
  with mock.patch(
      "nemo.agent.TURN_CARD_ROLLOVER_BYTE_LIMIT", 650):
    channel, _budget = _run_idle_notifier([
      BackgroundTurnDoneEvent(text="a" * 120, task_id="bmon1"),
      BackgroundTurnDoneEvent(text="b" * 120, task_id="bmon1"),
    ], monitors=monitors)

  # Only the continuation is a NEW card; the first report (and the freeze of
  # the marker) are edits of the card the watch's own turn created.
  assert len(channel.sent_cards) == 1
  frozen_id, frozen = channel.updated_cards[-1]
  assert frozen_id == "om_marker_bmon1"
  assert [mid for mid, _c in channel.updated_cards] == ["om_marker_bmon1"] * 2
  assert _card_blocks(frozen)[-1] == "a" * 120
  assert "续卡见下一张" in _card_footer(frozen)

  _chat, continuation = channel.sent_cards[0]
  assert _idle_title(continuation) == "👀 v8 训练 + ckpt150 评估 · 续 2"
  assert _card_blocks(continuation) == ["b" * 120]
  # The report count carries across the rollover.
  assert "已汇报 2 次" in _card_footer(continuation)


class _IdleSpyAgent(_FakeAgent):
  """Captures the idle handler and every prompt handed to run_turn.

  Toggles ``channel.turn_active`` so the fake channel can tell the main loop's
  idle ``receive`` apart from the turn's signal-watcher ``receive`` — a real
  background notification only ever surfaces while idle.
  """

  def __init__(self):
    super().__init__()
    self.turn_prompts: list[str] = []
    self.idle_handler = None
    self.channel = None

  def set_idle_notifier(self, handler):
    self.idle_handler = handler

  def supports_steering(self):
    return False

  async def run_turn(self, prompt, on_event):
    self.turn_prompts.append(prompt)
    if self.channel is not None:
      self.channel.turn_active = True
    try:
      return await super().run_turn(prompt, on_event)
    finally:
      if self.channel is not None:
        self.channel.turn_active = False


class _IdleLoopChannel(_FakeChannel):
  """Inbox-backed channel whose idle ``receive`` can fire idle notifications.

  ``triggers`` maps a 1-based *idle* ``receive`` call number to a callable
  invoked just before that call returns — standing in for the SDK thread
  surfacing a between-turn event.
  """

  def __init__(self, _chat_id, script, triggers=None):
    super().__init__(_chat_id)
    self._script = list(script)
    self._inbox: list[IncomingMessage] = []
    self._triggers = dict(triggers or {})
    self._idle_receives = 0
    self.turn_active = False
    self.sent_cards: list[tuple[str, object]] = []

  def push_back(self, message):
    self._inbox.append(message)

  async def send_card(self, chat_id, card):
    self.sent_cards.append((chat_id, card))
    return "om_card"

  async def update_card(self, card_id, card):
    self.sent_cards.append((card_id, card))
    return card_id

  async def receive(self, timeout=300):
    del timeout
    if self.turn_active:
      # The turn's signal watcher. Messages "sent" while a turn runs are not
      # what this test exercises, so it never sees the script or the inbox.
      await asyncio.sleep(0.01)
      return None
    self._idle_receives += 1
    fire = self._triggers.pop(self._idle_receives, None)
    if fire is not None:
      fire()
      for _ in range(3):
        await asyncio.sleep(0)
    if self._inbox:
      return self._inbox.pop(0)
    if self._script:
      return self._script.pop(0)
    return None


def _user_message(text, message_id):
  return IncomingMessage(
    event_type="im.message.receive_v1", chat_id="oc_test",
    sender_id="ou_user", message_id=message_id, msg_type="text",
    text=text, create_time="1",
  )


def test_idle_notifications_drive_real_turns_and_reset_on_user_message(
    tmp_path,
):
  """End-to-end through main_loop: notification -> turn, capped, re-armed."""
  agent = _IdleSpyAgent()
  agent.channel = None
  captured: dict[str, object] = {}
  # Budget snapshot taken just before the post-user notification fires. It is
  # the only unambiguous reading: /exit is itself a real user message, so the
  # budget is re-zeroed again by the time main_loop returns.
  budget_after_user: list[int] = []

  def _burst():
    for i in range(4):
      agent.idle_handler(BackgroundTaskDoneEvent(
        task_id=f"burst{i}", status="completed"))

  def _after_user():
    budget_after_user.append(captured["budget"].consecutive)
    agent.idle_handler(BackgroundTaskDoneEvent(
      task_id="after_user", status="completed"))

  channel = _IdleLoopChannel(
    "oc_test",
    script=[
      _user_message("hi", "om_1"),
      _user_message("second", "om_2"),
      _user_message("/exit", "om_3"),
    ],
    triggers={2: _burst, 6: _after_user},
  )
  agent.channel = channel
  real_notifier_for = _idle_notifier_for

  def _spy_notifier_for(
    channel_, chat_id, budget, pending, loop, monitors, clear_monitor,
    announce_started,
  ):
    captured["budget"] = budget
    captured["announce_started"] = announce_started
    return real_notifier_for(
      channel_, chat_id, budget, pending, loop, monitors, clear_monitor,
      announce_started)

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=agent), \
       mock.patch("nemo.agent._idle_notifier_for",
                  side_effect=_spy_notifier_for), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  # "hi", the 3 budgeted notifications, "second", then one more notification
  # (the 4th of the burst fell back to a card).
  assert agent.turn_prompts[0] == "hi"
  assert agent.turn_prompts[4] == "second"
  idle_prompts = [
    p for p in agent.turn_prompts if p.startswith(_IDLE_PROMPT_PREFIX)]
  assert len(idle_prompts) == 4
  assert "burst0" in idle_prompts[0]
  assert "after_user" in idle_prompts[-1]
  # The burst spent the whole budget, and "second" re-armed it: the
  # notification that arrived after it saw 0 (and so ran a turn rather than
  # falling back to a card).
  assert budget_after_user == [0]
  # One fallback card for the 4th notification of the burst.
  fallback = [
    c for _, c in channel.sent_cards
    if c.get("header", {}).get("title", {}).get("content") == "✅ 后台任务完成"]
  assert len(fallback) == 1


def test_monitor_reports_append_to_the_marker_card(tmp_path):
  """Arming a Monitor and reporting on it share ONE card.

  The 👀 marker is not a separate notice: it is the watch's card, and every
  report appends to it, so the chat has one legible card per Monitor.
  """
  sent_cards: list[object] = []

  class _CapturingChannel(_FakeChannel):
    def __init__(self, _chat_id):
      super().__init__(_chat_id)
      self.updated_cards: list[tuple[str, object]] = []

    async def send_card(self, _chat_id, card):
      sent_cards.append(card)
      return f"om_card_{len(sent_cards)}"

    async def update_card(self, card_id, card):
      self.updated_cards.append((card_id, card))
      return card_id

  class _ArmingAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Monitor", first=True))
        on_event(TaskStartedEvent(
          task_id="bmon1", description="light LoRA training progress",
          task_type="local_bash", tool_name="Monitor",
          command="until [ -f /tmp/x.exit ]; do sleep 20; done",
          timeout_ms=3600000))
        on_event(AnswerEvent("盯着了"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  registries: list[MonitorCards] = []

  class _CapturingCards(MonitorCards):
    def __init__(self):
      super().__init__()
      registries.append(self)

  channel = _CapturingChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="你给我盯一下", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ]

  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_ArmingAgent()), \
       mock.patch("nemo.agent.MonitorCards", _CapturingCards), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  registry = registries[0]
  entry = registry.get("bmon1")
  assert entry is not None
  marker_index = next(
    i for i, c in enumerate(sent_cards)
    if c.get("header", {}).get("title", {}).get("content")
    == "👀 light LoRA training progress")
  assert entry.message_id == f"om_card_{marker_index + 1}"

  asyncio.run(_deliver_idle_card(
    channel, "oc_test", registry, "bmon1", "第一轮：loss 0.82"))

  (msg_id, card), = [
    u for u in channel.updated_cards if u[0] == entry.message_id]
  assert msg_id == entry.message_id
  # The title is the Monitor's own name and does not change.
  assert _idle_title(card) == "👀 light LoRA training progress"
  blocks = _card_blocks(card)
  assert "第一轮：loss 0.82" in blocks
  assert any("task bmon1" in b for b in blocks)
  # Footer keeps the cadence and says how many reports are in the card.
  footer = _card_footer(card)
  assert "每 20 秒检查一次" in footer
  assert "已汇报 1 次" in footer


def test_a_finished_monitor_marks_its_card_ended(tmp_path):
  """A dead watch's card must SAY it is dead.

  The model routinely stops a watch whose command turned out to be wrong and
  re-arms a corrected one with the same description — 2026-10-29 in
  oc_956058b1…, where the first Monitor's `grep 'Iter N:'` never matched
  mlx's rich UI, so it was stopped 37s later and re-armed. The chat was left
  with two identical 👀 cards and nothing to say which was live: a card that
  simply stops changing looks exactly like one that is still working.
  """
  sent_cards: list[object] = []

  class _CapturingChannel(_FakeChannel):
    def __init__(self, _chat_id):
      super().__init__(_chat_id)
      self.updated_cards: list[tuple[str, object]] = []

    async def send_card(self, _chat_id, card):
      sent_cards.append(card)
      return f"om_card_{len(sent_cards)}"

    async def update_card(self, card_id, card):
      self.updated_cards.append((card_id, card))
      return card_id

  class _ArmingAgent(_FakeAgent):
    def supports_steering(self):
      return False

    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Monitor", first=True))
        on_event(TaskStartedEvent(
          task_id="bmon1", description="v7 collect LoRA 训练进度",
          task_type="local_bash", tool_name="Monitor",
          command="while true; do echo tick; sleep 300; done",
          timeout_ms=3600000))
        # The watch turned out to be broken; the model stops it and arms a
        # corrected one with the SAME description. The second card is
        # legitimate — the first must not look live.
        on_event(TaskDoneEvent(task_id="bmon1", status="stopped"))
        on_event(TaskStartedEvent(
          task_id="bmon2", description="v7 collect LoRA 训练进度",
          task_type="local_bash", tool_name="Monitor",
          command="while true; do echo tick; sleep 300; done",
          timeout_ms=3600000))
        on_event(AnswerEvent("盯着了"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  registries: list[MonitorCards] = []

  class _CapturingCards(MonitorCards):
    def __init__(self):
      super().__init__()
      registries.append(self)

  channel = _CapturingChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_1", msg_type="text",
      text="挂个监控", create_time="1"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2"),
  ]

  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_ArmingAgent()), \
       mock.patch("nemo.agent.MonitorCards", _CapturingCards), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  registry = registries[0]
  markers = [
    c for c in sent_cards
    if c.get("header", {}).get("title", {}).get("content")
    == "👀 v7 collect LoRA 训练进度"]
  assert len(markers) == 2, "both arms keep their own 👀 card"
  # The stopped watch's card was closed and greyed out…
  first_id = "om_card_%d" % (sent_cards.index(markers[0]) + 1)
  closed = [c for mid, c in channel.updated_cards if mid == first_id]
  assert closed, "the stopped watch's card must be patched, not left running"
  assert "⏹ 已停止" in _card_footer(closed[-1])
  assert closed[-1]["header"]["template"] == "grey"
  # …and it is no longer a candidate for attribution (it is kept only so a
  # wrap-up tagged with the dead id lands on that card instead of a 🔔 one).
  ended = registry.get("bmon1")
  assert ended is not None and ended.ended == "⏹ 已停止"
  assert registry.sole_live_task_id() == "bmon2"
  # The re-armed watch is untouched and still owns its card.
  entry = registry.get("bmon2")
  assert entry is not None
  assert entry.ended == ""


def test_control_a_closed_monitor_card_keeps_looking_live(tmp_path):
  """The end mark is what distinguishes a dead watch's card from a live one.

  Permanent control for ``test_a_finished_monitor_marks_its_card_ended``:
  with the closing PATCH disabled (its trigger is the only thing that sets
  ``ended``), the card is retired silently and still reads as armed — which
  is exactly the confusion this feature removes.
  """
  sent_cards: list[object] = []

  class _CapturingChannel(_FakeChannel):
    def __init__(self, _chat_id):
      super().__init__(_chat_id)
      self.updated_cards: list[tuple[str, object]] = []

    async def send_card(self, _chat_id, card):
      sent_cards.append(card)
      return f"om_card_{len(sent_cards)}"

    async def update_card(self, card_id, card):
      self.updated_cards.append((card_id, card))
      return card_id

  class _ArmingAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Monitor", first=True))
        on_event(TaskStartedEvent(
          task_id="bmon1", description="v7 collect LoRA 训练进度",
          task_type="local_bash", tool_name="Monitor",
          command="while true; do echo tick; sleep 300; done",
          timeout_ms=3600000))
        on_event(TaskDoneEvent(task_id="bmon1", status="stopped"))
        on_event(AnswerEvent("盯着了"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _CapturingChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_1", msg_type="text",
      text="挂个监控", create_time="1"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2"),
  ]

  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  # The control: a card that never learns it ended (the pre-fix behaviour).
  def _no_end(self, status):
    del status
    return self.clone()

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_ArmingAgent()), \
       mock.patch.object(MonitorCard, "finished", _no_end), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  marker_index = next(
    i for i, c in enumerate(sent_cards)
    if c.get("header", {}).get("title", {}).get("content")
    == "👀 v7 collect LoRA 训练进度")
  marker_id = "om_card_%d" % (marker_index + 1)
  closed = [c for mid, c in channel.updated_cards if mid == marker_id]
  assert closed, "the card is still patched (it is the start marker)"
  assert all("已停止" not in _card_footer(c) for c in closed)
  footer = _card_footer(closed[-1])
  assert "已挂上，有结果会自动汇报" in footer


def test_task_started_posts_one_marker_card_and_skips_subagents(tmp_path):
  """Arming a Monitor / background Bash must be visible in the chat at once.

  2026-10-29: a group was told 盯着了 and the Monitor only spoke on its
  terminal sentinel, so the chat showed nothing for 31 minutes while the
  watched job ran normally — the user concluded no monitor had been armed.
  The marker card makes the arming itself observable at the moment it
  happens. Subagents are turn-internal parallel work and must stay silent
  (a fan-out of three would otherwise post three cards).
  """
  sent_cards: list[object] = []

  class _CapturingChannel(_FakeChannel):
    async def send_card(self, _chat_id, card):
      sent_cards.append(card)
      return f"om_card_{len(sent_cards)}"

    async def update_card(self, card_id, _card):
      return card_id

  class _ArmingAgent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Monitor", first=True))
        on_event(TaskStartedEvent(
          task_id="bmon1", description="light LoRA training progress",
          task_type="local_bash", tool_name="Monitor",
          command="until [ -f /tmp/x.exit ]; do sleep 20; done",
          timeout_ms=3600000))
        # Same task announced twice (replayed system message) → one card.
        on_event(TaskStartedEvent(
          task_id="bmon1", description="light LoRA training progress",
          task_type="local_bash", tool_name="Monitor"))
        on_event(TaskStartedEvent(
          task_id="a_sub", description="explore the repo",
          task_type="local_agent", tool_name="Task"))
        # A plain Bash call the CLI promoted to a task is ALSO local_bash —
        # it must not be announced as a monitor (2026-10-29: two "监控已挂上"
        # cards landed on a git merge / go build turn).
        on_event(TaskStartedEvent(
          task_id="bcmd1", description="Merge main into branch",
          task_type="local_bash", tool_name="Bash"))
        # Unknown spawning tool (older CLI, no tool_use_id) — stay silent
        # rather than claim a watch that may not exist.
        on_event(TaskStartedEvent(
          task_id="bunk1", description="something long-running",
          task_type="local_bash"))
        on_event(AnswerEvent("盯着了"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _CapturingChannel("oc_test")
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg", msg_type="text",
      text="你给我盯一下", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="2",
    ),
  ]

  async def _recv(timeout=300):
    del timeout
    if channel._messages:
      return channel._messages.pop(0)
    return None
  channel.receive = _recv

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_ArmingAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  titles = [c["header"]["title"]["content"] for c in sent_cards
            if c.get("header")]
  # The title is the Monitor's own description — the model names the watch,
  # and that name stays fixed while its card is updated.
  markers = [c for c in sent_cards
             if c.get("header", {}).get("title", {}).get("content")
             == "👀 light LoRA training progress"]
  assert len(markers) == 1, titles
  blob = json.dumps(markers[0], ensure_ascii=False)
  assert "bmon1" in blob
  # The card says how often it actually looks ("已挂上" alone left the user
  # guessing when a result might appear).
  assert "每 20 秒检查一次" in blob
  assert "最长 1 小时" in blob
  # Nothing but the Monitor may get a card: not the subagent, not the
  # Bash-spawned task, not an unidentified local_bash task.
  blob = json.dumps(sent_cards, ensure_ascii=False)
  assert "explore the repo" not in blob
  assert "Merge main into branch" not in blob
  assert "something long-running" not in blob
  assert "bcmd1" not in blob and "bunk1" not in blob


def test_leftover_monitors_are_announced_once_after_a_restart(tmp_path):
  """A restart kills every Monitor; the model must not pretend otherwise.

  Monitors are child processes of the CLI, so the new daemon has none — but
  the resumed transcript still contains the "盯着了" and the 👀 card. Without
  this notice the model answers "还在监控" from stale context. The notice is
  injected into the FIRST turn only, and it tells the model not to re-arm on
  its own (2026-10-29: 重启或 /clear 就是要清干净，只有用户再说才重挂).
  """
  prompts: list[str] = []
  recorded: list[tuple[str, str]] = []

  class _StaleDB(_FakeDB):
    def __init__(self, project_dir):
      super().__init__(project_dir)
      self._taken = False

    def take_stale_monitors(self, _chat_id):
      if self._taken:
        return []
      self._taken = True
      return [("btask1", "watch the LoRA training")]

    def record_monitor(self, _chat_id, task_id, description=""):
      recorded.append((task_id, description))

  class _PromptAgent(_FakeAgent):
    def __init__(self):
      self.turns = 0

    def supports_steering(self):
      return False

    async def run_turn(self, prompt, on_event):
      prompts.append(prompt)
      self.turns += 1
      turn = self.turns

      def _emit():
        # The real adapter emits from the SDK thread; emitting straight from
        # the main loop would deadlock on _await_channel (which blocks until
        # the main loop runs the coroutine it schedules).
        if turn == 1:
          # The model re-arms a watch in the first turn; it must be persisted.
          on_event(TaskStartedEvent(
            task_id="bmon2", description="new watch",
            task_type="local_bash", tool_name="Monitor"))
        on_event(AnswerEvent("ok"))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  channel = _FakeChannel("oc_test")
  channel.send_card = mock.AsyncMock(return_value="om_card")
  channel.update_card = mock.AsyncMock(side_effect=lambda cid, _c: cid)
  channel._messages = [
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg1", msg_type="text",
      text="还在盯着吗", create_time="1",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_msg2", msg_type="text",
      text="继续", create_time="2",
    ),
    IncomingMessage(
      event_type="im.message.receive_v1",
      chat_id="oc_test", sender_id="ou_user",
      message_id="om_exit", msg_type="text",
      text="/exit", create_time="3",
    ),
  ]

  async def _recv(timeout=300):
    del timeout
    if not channel._messages:
      return None
    nxt = channel._messages[0]
    if nxt.message_id == "om_exit" and len(prompts) < 2:
      # Hold /exit back until the follow-up turn exists. Otherwise turn 1's
      # watcher drains the whole queue, hits /exit, and the loop breaks with
      # only one prompt — the "injected exactly once" half never runs.
      await asyncio.sleep(0.02)
      return None
    return channel._messages.pop(0)
  channel.receive = _recv
  # A message consumed mid-turn is requeued by the daemon; the fake has to
  # actually put it back or the follow-up turn's input is lost.
  channel.push_back = lambda m: channel._messages.insert(0, m)

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret", "email": "u@e.com",
  }), \
       mock.patch("nemo.agent.Database", _StaleDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_PromptAgent()), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))

  assert rc == 0
  assert len(prompts) == 2, prompts
  assert "watch the LoRA training" in prompts[0]
  assert "已经随着进程终止全部停止" in prompts[0]
  assert "不要重新挂" in prompts[0]
  # Consumed: the second turn is just the user's message.
  assert "已经随着进程终止全部停止" not in prompts[1]
  # Re-arming in turn 1 is persisted for the NEXT restart.
  assert ("bmon2", "new watch") in recorded


# -- closed-fork Merge / Discard buttons -------------------------------------


class _SpyForkManager:
  """Stands in for ForkManager so a card-action click is observable."""

  instances: list["_SpyForkManager"] = []

  def __init__(self, *_a, **_kw):
    self.branch_actions: list[tuple[str, str]] = []
    self._tasks: set = set()
    _SpyForkManager.instances.append(self)

  def get(self, _tid):
    return None

  def dormant_branch(self, _tid):
    return None

  async def notice_dormant(self, _info):
    pass

  def count(self):
    return 0

  def branch_labels(self):
    return []

  async def branch_action(self, action, card_msg_id):
    self.branch_actions.append((action, card_msg_id))
    return True

  async def open(self, **_kw):
    pass

  async def close(self, _tid):
    return False

  async def interrupt(self, _tid):
    pass

  async def notice(self, _tid, _text):
    pass

  async def route(self, _tid, _text, message_id=""):
    pass

  async def shutdown(self):
    pass


def test_fork_branch_action_click_acts_on_the_branch(tmp_path):
  """A Merge / Discard click on a CLOSED fork's card must reach
  ForkManager.branch_action with the card's own message id (the frozen note
  is keyed by it) — outside any turn, since the fork is already closed."""
  from nemo.channel import IncomingMessage
  from nemo.fork import encode_branch_action

  _SpyForkManager.instances.clear()
  action = encode_branch_action(
    "fork_merge", str(tmp_path), "nemo/fork-x", "main")
  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="card.action.trigger", chat_id="oc_test",
      operator_id="ou_user", sender_id="ou_user",
      message_id="om_close_card",
      action_value={"action": action, "chat_id": "oc_test"},
      create_time="1"),
    # A plain message gives the spawned branch_action task a loop turn.
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_ping", msg_type="text",
      text="/ping", create_time="2"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="3"),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent.ForkManager", _SpyForkManager), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude"))

  assert rc == 0
  calls = [c for m in _SpyForkManager.instances for c in m.branch_actions]
  assert calls == [(action, "om_close_card")], calls


def test_fork_branch_action_from_a_stranger_is_ignored(tmp_path):
  """Merging or deleting a branch is a repo mutation — a chat member who is
  not the operator/coowner/guest must not be able to trigger it."""
  from nemo.channel import IncomingMessage
  from nemo.fork import encode_branch_action

  _SpyForkManager.instances.clear()
  action = encode_branch_action("fork_drop", str(tmp_path), "nemo/fork-x", "")
  queued = _QueuedChannel("oc_test", [
    IncomingMessage(
      event_type="card.action.trigger", chat_id="oc_test",
      operator_id="ou_stranger", sender_id="ou_stranger",
      message_id="om_close_card",
      action_value={"action": action, "chat_id": "oc_test"},
      create_time="1"),
    IncomingMessage(
      event_type="im.message.receive_v1", chat_id="oc_test",
      sender_id="ou_user", message_id="om_exit", msg_type="text",
      text="/exit", create_time="2"),
  ])

  with mock.patch("nemo.agent.load_credentials", return_value={
    "app_id": "app_id", "app_secret": "app_secret",
    "email": "user@example.com",
  }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=queued), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent.ForkManager", _SpyForkManager), \
       mock.patch("nemo.agent._send_response", new=mock.AsyncMock()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-7", agent="claude"))

  assert rc == 0
  calls = [c for m in _SpyForkManager.instances for c in m.branch_actions]
  assert calls == [], calls


def test_a_truncated_parent_row_is_not_quoted():
  """The DB cap is visible on the row; the lookup must then defer to Lark."""
  from nemo.db import TRUNCATION_MARKER
  from nemo.agent import _recorded_parent_text

  assert _recorded_parent_text({"text": "answer"}) == "answer"
  assert _recorded_parent_text(
    {"text": "answer" + TRUNCATION_MARKER}) is None
  assert _recorded_parent_text({"text": ""}) is None
  assert _recorded_parent_text(None) is None


# ---------------------------------------------------------------------------
# Turn-card transport wiring (CARDKIT_PLAN.md Stage A2b2)
# ---------------------------------------------------------------------------
#
# One turn owns ONE message: the agent sends through ``send_turn_card`` once,
# feeds every later state through ``update_turn_card``, and always renders the
# Done card with the canonical builder so the final render is identical on
# both transports.

class _TransportTurnChannel(_QueuedChannel):
  def __init__(self):
    super().__init__("oc_test", [
      IncomingMessage(
        event_type="im.message.receive_v1", chat_id="oc_test",
        sender_id="ou_user", message_id="om_work", msg_type="text",
        text="work", create_time="1",
      ),
      IncomingMessage(
        event_type="im.message.receive_v1", chat_id="oc_test",
        sender_id="ou_user", message_id="om_exit", msg_type="text",
        text="/exit", create_time="2",
      ),
    ])
    self._done_rendered = False
    self.sent_turn_cards: list[tuple[CardRef, dict]] = []
    self.turn_updates: list[tuple[CardRef, dict, bool]] = []
    self.events: list[str] = []
    self.streamed: list[str] = []
    self.stops = 0

  async def stream_turn_answer(self, ref, text, *, elapsed=0):
    self.events.append("stream")
    self.streamed.append(text)
    return ref

  async def stop_turn_answer_stream(self, _ref):
    self.events.append("stop-stream")
    self.stops += 1

  async def receive(self, timeout=300):
    if self._messages and self._messages[0].text == "/exit":
      for _ in range(300):
        if self._done_rendered:
          break
        await asyncio.sleep(0.01)
    return await super().receive(timeout)

  async def send_turn_card(self, _chat_id, card):
    ref = CardRef(message_id="om_entity", card_id="card_entity")
    self.sent_turn_cards.append((ref, card))
    return ref

  async def update_turn_card(self, ref, card, *, force=False):
    self.turn_updates.append((ref, card, force))
    if cards.is_done_card(card):
      self.events.append("done")
      self._done_rendered = True
    return ref


def _run_transport_turn(tmp_path, channel, answer="Final answer"):
  class _Agent(_FakeAgent):
    async def run_turn(self, _prompt, on_event):
      def _emit():
        on_event(ProgressEvent(kind="tool", summary="Read: a.py", first=True))
        on_event(AnswerEvent(answer))
        on_event(DoneEvent(cost=0.0, usage={"input_tokens": 1}))

      await asyncio.to_thread(_emit)
      return 0.0, {"input_tokens": 1}

  with mock.patch("nemo.agent.load_credentials", return_value={
        "app_id": "app_id", "app_secret": "app_secret",
        "email": "user@example.com",
      }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent",
                  return_value=_Agent()), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("nemo.agent.time.time", return_value=1000.0), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))
  assert rc == 0
  return channel


def _final_card(channel):
  done = [card for _ref, card, _force in channel.turn_updates
          if cards.is_done_card(card)]
  assert done, "no Done card was rendered through the turn-card transport"
  return done[-1]


def test_entity_turn_sends_one_card_and_forces_the_done_update(tmp_path):
  channel = _run_transport_turn(
    tmp_path, _TransportTurnChannel())

  assert len(channel.sent_turn_cards) == 1
  ref, first_card = channel.sent_turn_cards[0]
  assert ref.card_id == "card_entity"
  # The initial working card is the ENTITY shape (addressable status element).
  assert any(el.get("element_id") == "status"
             for el in first_card["body"]["elements"]), first_card
  # Every later state reuses the same entity handle.
  assert channel.turn_updates
  assert all(r.card_id == "card_entity" for r, _c, _f in channel.turn_updates)
  # The Done update is final (force=True → never dropped / always PUT).
  done = [force for _r, card, force in channel.turn_updates
          if cards.is_done_card(card)]
  assert done and all(done)


class _ArtifactTurnChannel(_TransportTurnChannel):
  _chat_mode = "group"
  deliver_reply_artifacts = LarkChannel.deliver_reply_artifacts
  _deliver_visualizations = LarkChannel._deliver_visualizations
  _reply_artifact_anchor = LarkChannel._reply_artifact_anchor
  _send_markdown_post = LarkChannel._send_markdown_post

  def _retry_on_auth_error(self, fn, *args):
    assert self.sent_turn_cards
    self.events.append("artifact")
    return fn(self.token, *args)


def test_marked_diff_is_posted_after_the_working_card_and_before_done(tmp_path):
  answer = "Explanation\n\n```diff post\n-old\n+new\n```"
  with mock.patch("nemo.lark_channel.lark_api.send_post") as post:
    channel = _run_transport_turn(tmp_path, _ArtifactTurnChannel(), answer)
  post.assert_called_once_with("tok", "oc_test", "```diff\n-old\n+new\n```")
  assert len(channel.sent_turn_cards) == 1
  assert channel.events.index("artifact") < channel.events.index("done")
  done = str(_final_card(channel))
  assert "Explanation" in done and "-old" not in done

  with mock.patch("nemo.lark_channel.lark_api.send_post", side_effect=RuntimeError("rejected")):
    channel = _run_transport_turn(tmp_path, _ArtifactTurnChannel(), answer)
  done = str(_final_card(channel))
  assert "Explanation" in done and "-old" in done and "```diff post" not in done


def test_claude_turn_sends_visualize_card_from_project_directory(tmp_path):
  (tmp_path / "demo.html").write_text("<button>Start</button>")
  answer = 'Explanation\n\n```visualize\n{"path":"demo.html","title":"Demo"}\n```'
  with mock.patch("nemo.lark_channel.lark_api.send_card") as send:
    channel = _run_transport_turn(tmp_path, _ArtifactTurnChannel(), answer)
  send.assert_called_once()
  token, chat_id, preview = send.call_args.args
  assert (token, chat_id) == ("tok", "oc_test")
  assert preview["header"]["title"]["content"] == "Demo"
  assert channel.events.index("artifact") < channel.events.index("done")
  done = str(_final_card(channel))
  assert "Explanation" in done and "Interactive preview sent" not in done
  assert "demo.html" not in done


def test_preview_only_turn_reuses_its_working_card(tmp_path):
  class _PreviewChannel(_ArtifactTurnChannel):
    async def update_turn_card(self, ref, card, *, force=False):
      if force and card.get("header", {}).get("title", {}).get("content") == "Demo":
        self._done_rendered = True
      return await super().update_turn_card(ref, card, force=force)

  (tmp_path / "demo.html").write_text("<button>Start</button>")
  answer = '```visualize\n{"path":"demo.html","title":"Demo"}\n```'
  with mock.patch("nemo.lark_channel.lark_api.send_card") as send:
    channel = _run_transport_turn(tmp_path, _PreviewChannel(), answer)
  send.assert_not_called()
  assert len(channel.sent_turn_cards) == 1
  ref, preview, force = channel.turn_updates[-1]
  assert ref == channel.sent_turn_cards[0][0]
  assert preview["header"]["title"]["content"] == "Demo"
  assert force
  assert not channel.streamed


def test_control_with_the_old_preview_notice_the_turn_delivers_two_cards(tmp_path, monkeypatch):
  from nemo.lark import livecodes

  prepare = livecodes.prepare_answer
  notice = "_Interactive preview sent as a separate card._"

  def retain_notice(text, working_dir, links):
    return [*prepare(text, working_dir, links), notice]

  monkeypatch.setattr(livecodes, "prepare_answer", retain_notice)
  (tmp_path / "demo.html").write_text("<button>Start</button>")
  answer = '```visualize\n{"path":"demo.html","title":"Demo"}\n```'
  with mock.patch("nemo.lark_channel.lark_api.send_card", return_value="om_preview") as send:
    channel = _run_transport_turn(tmp_path, _ArtifactTurnChannel(), answer)
  send.assert_called_once()
  assert len(channel.sent_turn_cards) == 1
  assert notice in str(_final_card(channel))


def test_the_done_card_is_the_canonical_render_not_the_entity_shape(tmp_path):
  """The FINAL card goes through the canonical builder even on the entity
  transport: it carries no element ids (nothing addresses it afterwards).
  That is what keeps Done byte-identical no matter which phase rendered it."""
  channel = _run_transport_turn(tmp_path, _TransportTurnChannel())

  done = _final_card(channel)
  assert not any("element_id" in el for el in done["body"]["elements"]), done


def test_entity_turn_streams_the_final_answer_before_the_done_put(tmp_path):
  """Stage B wiring: the answer is typed onto the entity card BEFORE the Done
  PUT, so the user sees it land and the PUT then replaces the card."""
  channel = _run_transport_turn(
    tmp_path, _TransportTurnChannel())

  assert channel.streamed == ["Final answer"]
  assert channel.events.index("stream") < channel.events.index("done")


def test_a_card_action_closes_an_open_answer_stream_first(tmp_path):
  """§3.3 invariant 4: any card interaction must close streaming before it is
  handled, or the platform keeps animating while the click is processed."""
  class _StopChannel(_TransportTurnChannel):
    def __init__(self):
      super().__init__()
      self._messages.insert(1, IncomingMessage(
        event_type="card.action.trigger", chat_id="oc_test",
        operator_id="ou_user",
        message_id="om_stop", action_value={"action": "stop"},
        create_time="1.5",
      ))

  channel = _run_transport_turn(tmp_path, _StopChannel())
  assert channel.stops >= 1
  assert channel.events[0] == "stop-stream"




def _fork_info(thread_id="omt_live", *, fork_id="20261220-230622-837b2d",
               closing=False):
  from nemo.fork import ForkInfo

  return ForkInfo(
    fork_id=fork_id, thread_id=thread_id, root_msg_id="om_root",
    anchor_msg_id="om_anchor",
    chat_id="oc_test", branch=f"nemo/fork-{fork_id}",
    worktree=f"/forks/{fork_id}", project="/proj", base="e84add2aacf0",
    writable=True, isolated=False, closing=closing,
    prompt0="review the auth flow")


def _card_markdown(card) -> str:
  """Every markdown string in a built card, joined — the card's readable body."""
  out: list[str] = []

  def walk(node):
    if isinstance(node, dict):
      if node.get("tag") == "markdown":
        out.append(str(node.get("content", "")))
      for value in node.values():
        walk(value)
    elif isinstance(node, list):
      for value in node:
        walk(value)

  walk(card)
  return "\n\n".join(out)


def _card_buttons(card) -> list[tuple[str, str]]:
  """(caption, action) for every button in a card, in order."""
  out = []
  for el in card.get("body", {}).get("elements", []):
    if el.get("tag") != "column_set":
      continue
    for col in el.get("columns", []):
      for btn in col.get("elements", []):
        out.append((btn["text"]["content"], btn["value"]["action"]))
  return out


def test_forks_lists_the_branches_with_a_button_for_each(tmp_path):
  """/forks answers in the main chat with one compact entry per branch, each
  carrying its origin (project + base + open time) and a `▶ n` button — the
  ONLY way in, since an in-chat applink is a silent no-op."""
  channel = _QueuedChannel(
    "oc_test",
    [_command_message("/forks"), _command_message("/exit", "om_end")])
  result, send = _run_with_forks(
    channel, [], tmp_path,
    infos=[_fork_info(), _fork_info("omt_done", closing=True)])

  assert result == 0
  del send
  # The startup card is also in `channel.cards`; the listing is the one that
  # carries the branch rows.
  listing = [c for c in channel.cards if "Forks (2)" in _card_markdown(c)]
  assert listing, f"/forks must post a listing card, got {channel.cards}"
  text = _card_markdown(listing[0])
  assert "nemo/fork-20261220-230622-837b2d" in text
  assert "stopped, cleanup pending" in text
  # Where the branch came from: base commit + open time; the single project
  # path is omitted (one project in this chat).
  assert "base e84add2 · opened 12-20 23:06" in text
  assert "from `/proj`" not in text
  # No dead link: the applink is a silent no-op from inside this chat.
  assert "applink" not in text
  # The BUTTON is the way in: one per entry, numbered to match the rows above.
  buttons = _card_buttons(listing[0])
  assert [caption.split(" · ")[0] for caption, _ in buttons] == ["▶ 1", "▶ 2"]
  assert all(action.startswith("fork_open:") for _, action in buttons)


def test_control_without_the_forks_handler_the_token_is_posted_verbatim(
  tmp_path,
):
  """Permanent control: `/forks` needs its own dispatch branch. Without one the
  token falls through to the dispatcher's text fallback and the user is shown
  `__forks__` instead of the listing — so the assertion is that the builder is
  what produced the reply, not that some text arrived."""
  import nemo.fork as fork_mod

  channel = _QueuedChannel(
    "oc_test", [_command_message("/forks"), _command_message("/exit", "om_end")])
  with mock.patch.object(fork_mod, "fork_listing_markdown",
                         return_value="SENTINEL-LISTING"):
    result, send = _run_with_forks(channel, [], tmp_path, infos=[_fork_info()])

  assert result == 0
  posted = [c.args[2] for c in send.await_args_list]
  posted += [_card_markdown(card) for card in channel.cards]
  assert "SENTINEL-LISTING" in posted, posted
  assert not any(p.strip() == "__forks__" for p in posted), posted


def test_the_main_loop_wires_branch_watches_to_the_thread_and_manager(
    tmp_path,
):
  """The main loop owns the single WatchManager and the single ForkManager;
  the branch-watch feature lives in the seam between them. Pin the seam:
  ForkManager receives arm_watch + stop_watches, a branch's arm call tags
  the watch with its thread/anchor/worktree, and a finished branch watch
  wakes the BRANCH model instead of queueing into the main chat."""
  from types import SimpleNamespace

  from nemo.watches import Watch

  captured: dict[str, object] = {}

  class _WatchStub:
    def __init__(self, **kwargs):
      captured["watch_kwargs"] = kwargs
      captured["watch"] = self
      self.armed: list[dict[str, object]] = []
      self.stopped: list[str] = []

    async def arm(self, **kwargs):
      self.armed.append(kwargs)
      return True, "已接管 watch w1"

    async def stop_thread(self, thread_id):
      self.stopped.append(thread_id)
      return 0

    def live_ids(self):
      return []

    async def close(self):
      pass

  class _ForkStub:
    def __init__(self, *_a, **_k):
      captured["fork_kwargs"] = _k
      captured["fork"] = self
      self.woken: list[object] = []

    def wake_for_watch(self, watch):
      self.woken.append(watch)

    def branch_labels(self):
      return []

    def get(self, _tid):
      return None

    def dormant_branch(self, _tid):
      return None

    async def notice_dormant(self, _info):
      pass

    async def shutdown(self):
      pass

  class _Channel(_QueuedChannel):
    def __init__(self):
      super().__init__("oc_test", [_command_message("/exit")])
      self.thread_anchors: list[str] = []
      self.pushed: list[object] = []
      self.updated: list[tuple[str, object]] = []

    async def send_card_in_thread(self, anchor, _card):
      self.thread_anchors.append(anchor)
      return "om_thread", "omt_1"

    async def update_card(self, card_id, card):
      self.updated.append((card_id, card))
      return card_id

    def push_back(self, message):
      self.pushed.append(message)

  channel = _Channel()
  with mock.patch("nemo.agent.load_credentials", return_value={
        "app_id": "app_id", "app_secret": "app_secret",
        "email": "user@example.com",
      }), \
       mock.patch("nemo.agent.Database", _FakeDB), \
       mock.patch("nemo.agent.LarkChannel", return_value=channel), \
       mock.patch("nemo.agent.build_coding_agent", return_value=_FakeAgent()), \
       mock.patch("nemo.agent.WatchManager", _WatchStub), \
       mock.patch("nemo.agent.ForkManager", _ForkStub), \
       mock.patch("nemo.group_config.load_config", return_value={}), \
       mock.patch("nemo.config.load_relay_config", return_value=("", "")), \
       mock.patch("signal.signal"):
    rc = asyncio.run(
      main_loop("oc_test", str(tmp_path), "claude-opus-4-6"))
  assert rc == 0

  fork_kwargs = captured["fork_kwargs"]
  watch_kwargs = captured["watch_kwargs"]
  watch_stub = captured["watch"]
  fork_stub = captured["fork"]
  arm_watch = fork_kwargs["arm_watch"]
  stop_watches = fork_kwargs["stop_watches"]
  assert arm_watch is not None and stop_watches is not None
  assert stop_watches.__self__ is watch_stub

  # Arming from a branch tags the watch with its thread, card anchor and
  # worktree (and never the main chat's spawn cwd).
  sess = SimpleNamespace(
    thread_id="omt_1", root_msg_id="om_root",
    workspace=SimpleNamespace(path="/tmp/wt"))
  ok, _reason = asyncio.run(arm_watch(sess, {
    "command": "sleep 1", "description": "build", "timeout_ms": 5000}))
  assert ok is True
  assert watch_stub.armed[-1] == {
    "chat_id": "oc_test", "description": "build", "command": "sleep 1",
    "timeout_ms": 5000, "thread_id": "omt_1", "root_msg_id": "om_root",
    "cwd": "/tmp/wt",
  }
  # A branch without a worktree (read-only) is refused, never armed.
  bad_ok, bad_reason = asyncio.run(arm_watch(
    SimpleNamespace(thread_id="omt_2", root_msg_id="om_r2", workspace=None),
    {"command": "sleep 1"}))
  assert bad_ok is False and "工作区" in bad_reason

  # The marker card and its reports go into the branch's thread.
  branch_watch = Watch(
    watch_id="wb1", description="build", command="echo hi", timeout_ms=0,
    chat_id="oc_test", started_at=0.0, thread_id="omt_1",
    root_msg_id="om_root", cwd="/tmp/wt")
  asyncio.run(watch_kwargs["on_start"](branch_watch))
  assert channel.thread_anchors == ["om_root"]
  asyncio.run(watch_kwargs["on_report"](branch_watch, "line one"))
  assert channel.updated and channel.updated[-1][0] == "om_thread"

  # Ending a branch watch wakes the branch model; the main chat's queue is
  # untouched. A main-chat watch still queues its done prompt as before.
  watch_kwargs["on_finished"](branch_watch)
  assert fork_stub.woken == [branch_watch]
  assert channel.pushed == []
  main_watch = Watch(
    watch_id="wm1", description="main", command="echo hi", timeout_ms=0,
    chat_id="oc_test", started_at=0.0, status="completed")
  watch_kwargs["on_finished"](main_watch)
  assert len(channel.pushed) == 1
  assert "watch wm1" in channel.pushed[0].text
  assert fork_stub.woken == [branch_watch]


@pytest.mark.parametrize("active", [False, True])
def test_change_command_uses_current_project_and_source(tmp_path, active):
  messages = [_command_message("/change"), _command_message("/exit", "om_end")]
  if active:
    messages.insert(0, _command_message("work", "om_work"))
  channel = _SignallingChannel(messages)
  agent = _CancelOnInterruptAgent()
  channel.send_diff = mock.AsyncMock()
  with mock.patch("nemo.agent.git_diff.read_diff", return_value=("+added\n", "")) as read:
    result, _ = _run_loop(channel, agent, tmp_path)
  assert result == 0
  assert agent.turns == int(active)
  read.assert_awaited_once_with(str(tmp_path))
  channel.send_diff.assert_awaited_once_with(
    "oc_test", "+added\n", "", source_message_id="om_cmd", thread_anchor="")


def test_change_command_in_fork_reads_the_fork_and_replies_there(tmp_path):
  channel = _SignallingChannel([
    replace(_command_message("/change"), thread_id="omt_branch"),
    _command_message("/exit", "om_end")])
  session = mock.Mock(root_msg_id="om_root", project_dir="/main")
  session.workspace.path = "/fork"
  with mock.patch.object(_ForkManagerStub, "get", side_effect=lambda tid: session if tid else None), \
       mock.patch("nemo.agent._send_diff") as send:
    result, _ = _run_with_forks(channel, [], tmp_path)
  assert result == 0
  send.assert_awaited_once_with(channel, "oc_test", "/fork", "om_cmd", "om_root")


def _diff_across_turn_end(tmp_path):
  started = asyncio.Event()
  resumed = asyncio.Event()
  finished = asyncio.Event()

  class Agent(_FakeAgent):
    async def run_turn(self, prompt, on_event):
      await asyncio.wait_for(started.wait(), 2)
      return 0.0, {"input_tokens": 1}

  class Channel(_SignallingChannel):
    async def receive(self, timeout=300):
      if self._messages and self._messages[0].text == "/exit":
        if asyncio.current_task() is self.watcher:
          # Only the main loop should consume /exit, after cancelling the watcher.
          await asyncio.Event().wait()
        resumed.set()
        await asyncio.wait_for(finished.wait(), 2)
      msg = await super().receive(timeout)
      if msg and msg.text == "/change":
        self.watcher = asyncio.current_task()
      return msg

  async def read(directory):
    started.set()
    try:
      await asyncio.wait_for(resumed.wait(), 2)
      return "+ok\n", ""
    finally:
      finished.set()

  channel = Channel([_command_message("work", "om_work"), _command_message("/change"),
                     _command_message("/exit", "om_end")])
  channel.send_diff = mock.AsyncMock()
  with mock.patch("nemo.agent.git_diff.read_diff", read):
    result, _ = _run_loop(channel, Agent(), tmp_path)
  assert result == 0 and started.is_set() and resumed.is_set()
  return channel.send_diff.await_count


def test_diff_delivery_survives_signal_watcher_cancellation(tmp_path):
  assert _diff_across_turn_end(tmp_path) == 1


def test_control_inline_diff_is_lost_at_turn_end(tmp_path):
  async def inline(*args, background):
    await nemo.agent._send_diff(*args)

  with mock.patch("nemo.agent._dispatch_diff", inline):
    assert _diff_across_turn_end(tmp_path) == 0


def test_slow_diff_does_not_block_esc(tmp_path):
  agent = _CancelOnInterruptAgent()
  channel = _SignallingChannel([
    _command_message("work", "om_work"), _command_message("/change"),
    _command_message("/esc", "om_stop"), _command_message("/exit", "om_exit")])
  channel.send_diff = mock.AsyncMock()

  async def read(directory):
    await asyncio.wait_for(agent._interrupted.wait(), 2)
    return "+ok\n", ""

  with mock.patch("nemo.agent.git_diff.read_diff", read):
    result, _ = _run_loop(channel, agent, tmp_path)
  assert result == 0 and agent.turns == 1
  channel.send_diff.assert_awaited_once()
