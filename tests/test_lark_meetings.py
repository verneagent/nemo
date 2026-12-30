import asyncio
from dataclasses import replace
import json
import shlex
from unittest.mock import Mock

import pytest

from nemo import config, group_config
from nemo.channel import IncomingMessage
from nemo.lark import api, meeting_voice, meetings
from nemo.lark_channel import LarkChannel


CHAT = "oc_test"
NUMBER = "870636296"
LINK = f"https://vc-sg.larksuite.com/j/{NUMBER}"
EVENT = IncomingMessage(
  event_type="im.message.receive_v1", chat_id=CHAT, sender_id="ou_user",
  message_id="om_meeting", msg_type="video_chat", text="[video_chat message]",
)


def _card(*, ended=None):
  return {
    "msg_type": "video_chat", "chat_id": CHAT, "message_id": EVENT.message_id,
    "sender": {"sender_type": "user", "id_type": "open_id", "id": "ou_user"},
    "body": {"content": json.dumps({
      "topic": "nemo的视频会议", "meet_number": NUMBER,
      "start_time": "1798608826000", "end_time": ended,
    })},
  }


def _text(message_id, *, thread_id="", parent_id=""):
  return replace(EVENT, msg_type="text", message_id=message_id,
                 thread_id=thread_id, parent_id=parent_id)


def _prepare(request):
  assert request is not None
  result = asyncio.run(request())
  return result.text if result is not None else None


def _tool_args(prompt):
  command = prompt.split("```sh\n", 1)[1].split("\n```", 1)[0]
  _, mode, module, *args = shlex.split(command)
  assert (mode, module) == ("-m", "nemo.lark.meetings")
  return args


def test_voice_tool_uses_the_shared_target_and_preserves_the_natural_invitation():
  router = meetings.MeetingMessages(Mock(), Mock())
  assert router.request(_text("share", thread_id="one"), LINK,
                        addressed=True, allow_voice=True) is None
  invitation = "进来一起聊两句吧"
  request = router.request(_text("invite", thread_id="one"), invitation,
                           addressed=True, allow_voice=True)
  result = asyncio.run(request())
  assert result.voice_url == LINK
  assert invitation in result.text
  assert router.request(_text("elsewhere", thread_id="two"), invitation,
                        addressed=True, allow_voice=True) is None
  assert router.request(_text("unaddressed", thread_id="one"), invitation,
                        addressed=False, allow_voice=True) is None
  assert router.request(_text("old_command", thread_id="one"), f"/meeting voice {LINK}",
                        addressed=True, allow_voice=True) is None


def test_control_without_voice_tool_support_natural_followup_does_not_select_a_voice_target(monkeypatch):
  router = meetings.MeetingMessages(Mock(), Mock())
  prepare = router.request
  monkeypatch.setattr(router, "request", lambda *args, **kwargs: prepare(
    *args, **{**kwargs, "allow_voice": False},
  ))
  router.request(_text("share"), LINK, addressed=True, allow_voice=True)
  request = router.request(_text("invite"), "进来一起聊两句吧",
                           addressed=True, allow_voice=True)
  assert asyncio.run(request()).voice_url == ""


def test_voice_tool_joins_only_on_model_call_and_returns_lark_failure(monkeypatch):
  calls = []

  class Bridge:
    def __init__(self, url):
      calls.append(url)

    async def offer(self):
      if len(calls) == 1:
        raise RuntimeError("The guest is still waiting for the host.")

    async def close(self):
      pass

  async def run():
    async with meeting_voice.open_turn_join_tool(LINK) as tool:
      assert tool.bridge is None
      assert calls == []
      path = shlex.split(tool.instruction.split("```sh\n", 1)[1].split("\n```", 1)[0])[-1]
      with pytest.raises(RuntimeError, match="waiting for the host"):
        await meeting_voice._request_join(path)
      assert tool.bridge is None
      assert "is ready" in await meeting_voice._request_join(path)
      assert tool.bridge is not None
      assert "is ready" in await meeting_voice._request_join(path)
      assert calls == [LINK, LINK]

  monkeypatch.setattr(meeting_voice, "LarkVoiceBridge", Bridge)
  asyncio.run(run())


def test_voice_tool_cancels_pending_browser_join_when_turn_ends(monkeypatch):
  async def run():
    started = asyncio.Event()
    closed = asyncio.Event()

    class Bridge:
      def __init__(self, url):
        assert url == LINK

      async def offer(self):
        started.set()
        await asyncio.Event().wait()

      async def close(self):
        closed.set()

    monkeypatch.setattr(meeting_voice, "LarkVoiceBridge", Bridge)
    async with asyncio.timeout(3):
      async with meeting_voice.open_turn_join_tool(LINK) as tool:
        path = shlex.split(tool.instruction.split("```sh\n", 1)[1].split("\n```", 1)[0])[-1]
        pending = asyncio.create_task(meeting_voice._request_join(path))
        await started.wait()
      assert closed.is_set()
      with pytest.raises(RuntimeError, match="could not accept"):
        await pending

  asyncio.run(run())


def test_lark_channel_reads_native_card_for_the_model_and_joins_only_on_tool_call(
    monkeypatch, capsys,
):
  load = Mock(return_value=_card())
  join = Mock()
  monkeypatch.setattr(api, "get_message", load)
  monkeypatch.setattr(api, "join_meeting", join)
  monkeypatch.setattr(LarkChannel, "token", property(lambda self: "token"))
  monkeypatch.setattr(config, "set_profile", Mock())
  monkeypatch.setattr(meetings, "profile_path", lambda: "/profile/test-bot.json")
  config_lookup = Mock(side_effect=AssertionError("Meeting tool must work without a config pin"))
  monkeypatch.setattr(group_config, "load_config", config_lookup)
  channel = LarkChannel(CHAT)

  async def handle():
    assert channel.meeting_request(replace(EVENT, chat_id="oc_other"), "",
                                   addressed=False) is None
    first = channel.meeting_request(EVENT, EVENT.text, addressed=False)
    duplicate = channel.meeting_request(EVENT, EVENT.text, addressed=False)
    assert first is not None and duplicate is not None
    return await asyncio.gather(first(), duplicate())

  result, dup_result = asyncio.run(handle())
  assert NUMBER in result.text
  assert dup_result is None
  load.assert_called_once_with("token", EVENT.message_id)
  join.assert_not_called()
  assert meetings.main(_tool_args(result.text)) == 0
  config_lookup.assert_not_called()
  config.set_profile.assert_called_once_with("test-bot")
  assert load.call_count == 2
  join.assert_called_once_with("token", NUMBER)
  assert f"joined Lark meeting {NUMBER}" in capsys.readouterr().out


def test_join_tool_returns_the_lark_error_and_nonzero_status_to_the_model(monkeypatch, capsys):
  denial = 'Lark 121027: This agent cannot join because "AI Summary" is turned off'
  monkeypatch.setattr(api, "join_meeting", Mock(side_effect=RuntimeError(denial)))
  monkeypatch.setattr(LarkChannel, "token", property(lambda self: "token"))
  monkeypatch.setattr(config, "set_profile", Mock())
  tool_args = ["--chat-id", CHAT, "join-number", NUMBER]
  assert meetings.main(tool_args) == 1
  result = capsys.readouterr()
  assert denial in result.err
  assert result.out == ""


def test_control_without_card_readback_the_relay_placeholder_cannot_join(monkeypatch):
  join = Mock()
  router = meetings.MeetingMessages(Mock(return_value=_card()), join)
  monkeypatch.setattr(meetings, "parse_card", lambda *args: ("", False))
  result = _prepare(router.request(EVENT, EVENT.text, addressed=False))
  assert "Could not read" in result
  assert "join-card" not in result
  join.assert_not_called()


@pytest.mark.parametrize("overrides", [
  {"chat_id": "oc_other"}, {"message_id": "om_other"}, {"deleted": True},
  {"msg_type": "text"}, {"body": {"content": "bad JSON"}},
  {"sender": {"sender_type": "app"}},
  {"sender": {"sender_type": "user", "id_type": "open_id", "id": "ou_other"}},
])
def test_unverified_card_cannot_join(overrides):
  join = Mock()
  router = meetings.MeetingMessages(Mock(return_value={**_card(), **overrides}), join)
  result = _prepare(router.request(EVENT, EVENT.text, addressed=True))
  assert "Could not read" in result
  assert "join-card" not in result
  with pytest.raises(ValueError, match="Could not read"):
    router.join(invitation=EVENT)
  join.assert_not_called()


def test_tool_rechecks_if_the_card_has_ended_since_prompt_preparation():
  join = Mock()
  load = Mock(side_effect=[_card(), _card(ended="1798609000000")])
  router = meetings.MeetingMessages(load, join)
  result = _prepare(router.request(EVENT, EVENT.text, addressed=False))
  assert "join-card" in result
  with pytest.raises(ValueError, match="already ended"):
    router.join(invitation=EVENT)
  join.assert_not_called()


def test_verified_direct_card_offers_main_voice_without_an_at_mention():
  join = Mock()
  load = Mock(side_effect=[_card(), _card(ended="1798609000000")])
  router = meetings.MeetingMessages(load, join)
  request = router.request(EVENT, EVENT.text, addressed=False, allow_voice=True)
  assert asyncio.run(request()).voice_url == f"https://vc.larksuite.com/j/{NUMBER}"
  join.assert_not_called()

  fresh_router = meetings.MeetingMessages(load, join)
  ended = fresh_router.request(EVENT, EVENT.text, addressed=False, allow_voice=True)
  result = asyncio.run(ended())
  assert not result.voice_url
  assert "already ended" in result.text


@pytest.mark.parametrize("shared", [
  NUMBER, "870 636 296", LINK, "会议 ID：870 636 296",
  f"Join the meeting:\nMeeting ID: 870 636 296\n{LINK}",
  f"Garland Diego邀请你加入Lark视频会议 会议 ID：870 636 296 会议链接：{LINK}",
])
def test_shared_number_or_link_needs_an_explicit_join(shared):
  load, join = Mock(), Mock()
  router = meetings.MeetingMessages(load, join)
  assert router.request(_text("om_link"), shared, addressed=False) is None
  assert router.request(_text("om_unaddressed"), "加入", addressed=False) is None
  load.assert_not_called()
  join.assert_not_called()
  result = _prepare(router.request(_text("om_join"), "请帮我加入会议", addressed=True))
  assert _tool_args(result)[-2:] == ["join-number", NUMBER]
  join.assert_not_called()


def test_explicit_target_and_quoted_target_stay_in_their_context():
  join = Mock()
  router = meetings.MeetingMessages(Mock(), join)
  router.request(_text("om_old", thread_id="omt_one"), NUMBER, addressed=True)
  router.request(_text("om_new", thread_id="omt_one"), "111222333", addressed=True)
  reply = _text("om_reply", thread_id="omt_one", parent_id="om_old")
  assert _tool_args(_prepare(router.request(reply, "加入", addressed=True)))[-1] == NUMBER
  no_target = _text("om_other_thread", thread_id="omt_two")
  assert router.request(no_target, "加入", addressed=True) is None
  assert "Ask for one" in _prepare(router.request(no_target, "加入会议", addressed=True))
  explicit = _text("om_explicit", thread_id="omt_two")
  requested = _prepare(router.request(explicit, f"/meeting join {LINK}", addressed=True))
  assert _tool_args(requested)[-2:] == ["join-number", NUMBER]
  join.assert_not_called()


@pytest.mark.parametrize("text", ["加入", "请加入项目", "加入 这个小组", "join", "join the team"])
def test_ordinary_join_requests_without_meeting_context_stay_in_chat(text):
  router = meetings.MeetingMessages(Mock(), Mock())
  assert router.request(_text("om_chat"), text, addressed=True) is None


def test_forwarded_internal_and_ambiguous_messages_cannot_join():
  load, join = Mock(), Mock()
  router = meetings.MeetingMessages(load, join)
  assert router.request(replace(EVENT, msg_type="merge_forward"), LINK, addressed=True) is None
  assert router.request(replace(EVENT, is_internal=True), "", addressed=True) is None
  ambiguous = f"/meeting join {LINK} https://vc-sg.larksuite.com/j/111222333"
  spoofed = f"/meeting join https://vc-sg.larksuite.com.example.org/j/{NUMBER}"
  for index, text in enumerate((ambiguous, spoofed)):
    action = router.request(_text(f"om_invalid_{index}"), text, addressed=True)
    assert "Ask for one" in _prepare(action)
  load.assert_not_called()
  join.assert_not_called()


def test_join_api_uses_tenant_token_and_meeting_number(monkeypatch):
  request = Mock(return_value={"code": 0, "data": None})
  monkeypatch.setattr(api, "_request", request)
  api.join_meeting("token", NUMBER)
  request.assert_called_once_with(
    f"{api.BASE_URL}/vc/v1/bots/join", "token",
    {"join_type": 1, "join_identify": {"meeting_no": NUMBER}}, timeout=10,
  )
