"""Tests for _to_incoming enrichment and helpers in nemo.lark_channel."""

import asyncio
import contextlib
import json
import threading
import time
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

from nemo.agent_factory import MediaVision
from nemo import cards
from nemo.channel import CardRef, IncomingMessage, MeetingTranscriptDelivery
from nemo.lark import api as lark_api
from nemo.lark import card_doc
from nemo.lark.events import LarkEvent, LarkEventStream
from nemo.turn import VoiceTranscriptEvent
from nemo.lark_channel import (
  EDGE_403_COOLDOWN,
  LarkChannel,
  _entity_answer_text,
  _expand_merge_forward,
  _extract_message_text,
  _to_incoming,
)


TOKEN = "t-test_token"


def _make_event(**overrides) -> LarkEvent:
  defaults = dict(
    event_type="im.message.receive_v1",
    chat_id="oc_123",
    chat_type="group",
    sender_id="ou_user1",
    message_id="om_msg1",
    msg_type="text",
    text="hello",
  )
  defaults.update(overrides)
  return LarkEvent(**defaults)


# ---------------------------------------------------------------------------
# File enrichment
# ---------------------------------------------------------------------------

@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/a.pdf")
def test_file_event_embeds_path(mock_dl):
  ev = _make_event(msg_type="file", file_key="fk_1", file_name="a.pdf", text="")
  msg = _to_incoming(ev, token=TOKEN)
  mock_dl.assert_called_once_with(TOKEN, "om_msg1", "fk_1", "a.pdf")
  assert "/tmp/a.pdf" in msg.text
  assert "a.pdf" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/a.pdf")
def test_file_event_appends_when_text_present(mock_dl):
  ev = _make_event(msg_type="file", file_key="fk_1", file_name="a.pdf", text="see attached")
  msg = _to_incoming(ev, token=TOKEN)
  assert msg.text.startswith("see attached")
  assert "/tmp/a.pdf" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_file", side_effect=RuntimeError("network"))
def test_file_download_failure_graceful(mock_dl):
  ev = _make_event(msg_type="file", file_key="fk_1", file_name="a.pdf", text="")
  msg = _to_incoming(ev, token=TOKEN)
  assert "failed" in msg.text.lower() or "a.pdf" in msg.text
  # Should not raise


# ---------------------------------------------------------------------------
# Image enrichment
# ---------------------------------------------------------------------------

@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_image_event_embeds_path(mock_dl):
  ev = _make_event(msg_type="image", image_key="ik_1", text="")
  msg = _to_incoming(ev, token=TOKEN)
  mock_dl.assert_called_once_with(TOKEN, "om_msg1", "ik_1")
  assert "/tmp/img.png" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_image_event_appends_when_text_present(mock_dl):
  ev = _make_event(msg_type="image", image_key="ik_1", text="check this")
  msg = _to_incoming(ev, token=TOKEN)
  assert msg.text.startswith("check this")
  assert "/tmp/img.png" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image", side_effect=RuntimeError("fail"))
def test_image_download_failure_graceful(mock_dl):
  """Image download failure should not crash; original text preserved."""
  ev = _make_event(msg_type="image", image_key="ik_1", text="caption")
  msg = _to_incoming(ev, token=TOKEN)
  # Text should still be usable (original or with warning)
  assert msg.text  # not empty


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_post_with_image_placeholder_replaced(mock_dl):
  """Post messages with [image] placeholder should replace it with path."""
  ev = _make_event(msg_type="post", image_key="ik_1", text="[image]\nlook at this")
  msg = _to_incoming(ev, token=TOKEN)
  assert "[image: /tmp/img.png]" in msg.text
  assert "[image]\n" not in msg.text  # placeholder replaced


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_post_with_image_no_msg_type_check(mock_dl):
  """Image key triggers download regardless of msg_type."""
  ev = _make_event(msg_type="post", image_key="ik_1", text="see this")
  msg = _to_incoming(ev, token=TOKEN)
  assert "/tmp/img.png" in msg.text


@mock.patch("nemo.status_tab.update_status")
def test_update_status_refreshes_vision_capability(mock_status):
  """update_status is the chokepoint that copies the model's media capability
  onto the channel (refreshed at startup and on every /model or /agent
  switch). Patch model_media_vision so the test doesn't depend on models.json."""
  ch = LarkChannel.__new__(LarkChannel)
  ch.chat_id = "oc_x"
  ch.credentials = {"app_id": "a", "app_secret": "s"}
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.agent_factory.model_media_vision") as mv:
    mv.return_value = MediaVision(image=True, video=False)
    asyncio.run(ch.update_status("vision-model", "idle", "claude"))
    assert (ch._model_sees_images, ch._model_sees_video) == (True, False)
    mv.return_value = MediaVision(image=False, video=False)
    asyncio.run(ch.update_status("text-model", "idle", "claude"))
    assert (ch._model_sees_images, ch._model_sees_video) == (False, False)


@mock.patch("nemo.status_tab.update_status")
def test_codex_upgrade_badge_preserves_effort_tab(mock_status):
  ch = LarkChannel.__new__(LarkChannel)
  ch.chat_id = "oc_x"
  ch.credentials = {"app_id": "a", "app_secret": "s"}

  async def update():
    await ch.update_status("codex-model", "idle", "codex", effort="high")
    await ch.set_codex_upgrade_badge("⬆️")

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.agent_factory.model_media_vision", return_value=MediaVision()):
    asyncio.run(update())

  mock_status.assert_called_with(
    "t", "oc_x", "codex-model", "idle", "codex", "⬆️", effort="high",
  )


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_image_no_vision_adds_nemo_vision_hint(mock_dl):
  """A model without native vision gets pointed at nemo-vision (and away from
  Read) for the image it just received."""
  ev = _make_event(msg_type="image", image_key="ik_1", text="")
  msg = _to_incoming(ev, token=TOKEN, model_sees_images=False)
  assert "[image: /tmp/img.png]" in msg.text
  assert "nemo-vision" in msg.text
  assert "Read tool" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_image_hint_forbids_guessing(mock_dl):
  """Anti-hallucination guard: the hint must tell the model to admit it can't
  see the image rather than fabricate a description if nemo-vision fails (the
  deepseek group guessed the photo's contents when nemo-vision was off PATH)."""
  ev = _make_event(msg_type="image", image_key="ik_1", text="")
  msg = _to_incoming(ev, token=TOKEN, model_sees_images=False)
  assert "NEVER guess" in msg.text
  assert "cannot see the" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_image_with_vision_has_no_hint(mock_dl):
  """A vision-capable model (default) sees the image itself — no hint."""
  ev = _make_event(msg_type="image", image_key="ik_1", text="")
  msg = _to_incoming(ev, token=TOKEN, model_sees_images=True)
  assert "[image: /tmp/img.png]" in msg.text
  assert "nemo-vision" not in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image",
            side_effect=["/tmp/a.png", "/tmp/b.png"])
def test_multiple_image_keys(mock_dl):
  """Comma-separated image keys should all be downloaded."""
  ev = _make_event(msg_type="post", image_key="ik_1,ik_2",
                   text="[image] and [image]")
  msg = _to_incoming(ev, token=TOKEN)
  assert "/tmp/a.png" in msg.text
  assert "/tmp/b.png" in msg.text
  assert mock_dl.call_count == 2


# ---------------------------------------------------------------------------
# Video ("media") enrichment
# ---------------------------------------------------------------------------

@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_media_event_emits_video_marker_and_hint(mock_dl):
  """A Lark video (media) message downloads the file and emits a [video: path]
  marker plus a hint to run nemo-vision (no agent sees video natively)."""
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="clip.mp4",
                   text="")
  msg = _to_incoming(ev, token=TOKEN)
  mock_dl.assert_called_once_with(TOKEN, "om_msg1", "fk_v", "clip.mp4")
  assert "[video: /tmp/v.mp4]" in msg.text
  assert "nemo-vision" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_media_event_appends_when_text_present(mock_dl):
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="clip.mp4",
                   text="看一下这个视频")
  msg = _to_incoming(ev, token=TOKEN)
  assert msg.text.startswith("看一下这个视频")
  assert "[video: /tmp/v.mp4]" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_media_video_capable_model_gets_bare_marker(mock_dl):
  """A video-capable model gets just the [video: path] marker, no hint."""
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="clip.mp4",
                   text="")
  msg = _to_incoming(ev, token=TOKEN, model_sees_video=True)
  assert "[video: /tmp/v.mp4]" in msg.text
  assert "nemo-vision" not in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_media_no_vision_helper_gives_bare_marker(mock_dl):
  """No vision helper configured on this machine → don't tell the agent to run
  nemo-vision (it would just fail); emit the bare [video: path] marker."""
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="clip.mp4",
                   text="")
  msg = _to_incoming(ev, token=TOKEN, model_sees_video=False, vision_helper=False)
  assert "[video: /tmp/v.mp4]" in msg.text
  assert "nemo-vision" not in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/img.png")
def test_image_no_vision_helper_no_hint(mock_dl):
  """Text-only model + no vision helper → bare [image: path], no hint."""
  ev = _make_event(msg_type="image", image_key="ik_1", text="")
  msg = _to_incoming(ev, token=TOKEN, model_sees_images=False, vision_helper=False)
  assert "[image: /tmp/img.png]" in msg.text
  assert "nemo-vision" not in msg.text


# ---------------------------------------------------------------------------
# Plain text is never enriched with a vision hint
# ---------------------------------------------------------------------------
# The STANDING nemo-vision note for text-only models lives in the system prompt
# (see test_claude_agent / test_vision_cli), NOT in per-message enrichment — so
# a plain text or slash-command message passes through untouched. The
# per-attachment [image:]/[video:] hints (tested above) are the only thing the
# channel layer appends, and only when media is actually attached.

def test_plain_text_not_enriched_for_textonly_model():
  ev = _make_event(msg_type="text", text="看一下 https://archive.is/xxx 的封面图")
  msg = _to_incoming(ev, token=TOKEN, model_sees_images=False)
  assert msg.text == "看一下 https://archive.is/xxx 的封面图"
  assert "nemo-vision" not in msg.text


def test_slash_command_not_enriched_for_textonly_model():
  """Regression guard: a text-only model must never see a hint glued onto a
  host slash command (that's what broke `/model` → 'switch to You…')."""
  for cmd in ("/model", "/model deepseek-v4-pro", "/clear", "/ping"):
    ev = _make_event(msg_type="text", text=cmd)
    msg = _to_incoming(ev, token=TOKEN, model_sees_images=False)
    assert msg.text == cmd


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_post_embedded_video_resolves_placeholder(mock_dl):
  """Video embedded in a post: msg_type=post + file_key + a [video]
  placeholder (relay convention). The daemon downloads it and fills the
  placeholder in place (not appended), preserving the caption."""
  ev = _make_event(msg_type="post", file_key="fk_v", file_name="clip.mp4",
                   text="[video]\n看看这个视频")
  msg = _to_incoming(ev, token=TOKEN)  # defaults: sees_video=False, helper=True
  mock_dl.assert_called_once_with(TOKEN, "om_msg1", "fk_v", "clip.mp4")
  assert "[video: /tmp/v.mp4]" in msg.text
  assert "看看这个视频" in msg.text       # caption preserved
  assert "[video]\n" not in msg.text      # bare placeholder replaced in place
  assert "nemo-vision" in msg.text        # no-vision model + helper → hint


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_post_embedded_video_no_helper_bare_marker(mock_dl):
  ev = _make_event(msg_type="post", file_key="fk_v", file_name="clip.mp4",
                   text="[video]\n看看")
  msg = _to_incoming(ev, token=TOKEN, vision_helper=False)
  assert "[video: /tmp/v.mp4]" in msg.text
  assert "nemo-vision" not in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_image", return_value="/tmp/thumb.png")
@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/v.mp4")
def test_media_skips_thumbnail_image(mock_file, mock_img):
  """A media message carries image_key (the video thumbnail). Only the video
  is downloaded; the thumbnail image must not produce a stray [image:] marker."""
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="clip.mp4",
                   image_key="thumb_key", text="")
  msg = _to_incoming(ev, token=TOKEN)
  mock_file.assert_called_once()
  mock_img.assert_not_called()
  assert "[image:" not in msg.text
  assert "[video: /tmp/v.mp4]" in msg.text


@mock.patch("nemo.lark_channel.lark_api.download_file", return_value="/tmp/fk_v.mp4")
def test_media_without_filename_defaults_mp4(mock_dl):
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="", text="")
  _to_incoming(ev, token=TOKEN)
  mock_dl.assert_called_once_with(TOKEN, "om_msg1", "fk_v", "fk_v.mp4")


@mock.patch("nemo.lark_channel.lark_api.download_file",
            side_effect=RuntimeError("network"))
def test_media_download_failure_graceful(mock_dl):
  ev = _make_event(msg_type="media", file_key="fk_v", file_name="clip.mp4",
                   text="")
  msg = _to_incoming(ev, token=TOKEN)
  assert "failed" in msg.text.lower() or "clip.mp4" in msg.text
  # Should not raise.


# ---------------------------------------------------------------------------
# Reply (parent_id) enrichment
# ---------------------------------------------------------------------------

@mock.patch("nemo.lark_channel.lark_api.get_message", return_value={
  "msg_type": "text",
  "body": {"content": json.dumps({"text": "original question"})},
})
def test_reply_includes_parent_as_secondary_context(mock_get):
  """User's own text must come first; the quoted parent is secondary
  context. Otherwise the model anchors on the quote and ignores the
  user's actual instruction."""
  ev = _make_event(parent_id="om_parent1")
  msg = _to_incoming(ev, token=TOKEN)
  mock_get.assert_called_once_with(
    TOKEN, "om_parent1",
    card_msg_content_type="user_card_content",
  )
  assert "original question" in msg.text
  # User text "hello" leads; the quoted context appears afterward.
  assert msg.text.index("hello") < msg.text.index("original question")
  # Framing makes it clear the quote is reference, not an instruction.
  assert "reference context" in msg.text or "earlier message" in msg.text


@mock.patch("nemo.lark_channel.lark_api.get_message", side_effect=RuntimeError("not found"))
def test_reply_parent_fetch_failure_graceful(mock_get):
  ev = _make_event(parent_id="om_parent1")
  msg = _to_incoming(ev, token=TOKEN)
  # Should fall back to original text without crashing
  assert "hello" in msg.text


@mock.patch("nemo.lark_channel.lark_api.get_message")
def test_reply_parent_lookup_preferred_over_api(mock_get):
  """parent_lookup (DB) wins over get_message — needed because Lark's
  get_message returns no body for interactive cards, so quoting a bot
  card previously yielded just '[interactive]'."""
  ev = _make_event(parent_id="om_card1")
  msg = _to_incoming(
    ev, token=TOKEN,
    parent_lookup=lambda mid: "Here is the delete account flow…",
  )
  mock_get.assert_not_called()
  assert "delete account flow" in msg.text
  # User text leads; quote is appended as secondary context.
  assert msg.text.index("hello") < msg.text.index("delete account flow")


@mock.patch("nemo.lark_channel.lark_api.get_message", return_value={
  "msg_type": "text",
  "body": {"content": json.dumps({"text": "from api"})},
})
def test_reply_parent_lookup_falls_through_to_api(mock_get):
  """When parent_lookup returns None, fall back to get_message API."""
  ev = _make_event(parent_id="om_parent2")
  msg = _to_incoming(
    ev, token=TOKEN,
    parent_lookup=lambda mid: None,
  )
  mock_get.assert_called_once_with(
    TOKEN, "om_parent2",
    card_msg_content_type="user_card_content",
  )
  assert "from api" in msg.text


# Jenkins bot CI card — real-world payload shape from list_messages
_JENKINS_CARD = {
  "msg_type": "interactive",
  "body": {"content": json.dumps({
    "title": "FiveD iOS Build (preview)",
    "elements": [
      [{"tag": "text", "text": "✅ Checkout\n⏳ EAS Build (local)"}],
      [{"tag": "hr"}],
      [{"tag": "a", "href": "https://x", "text": "79f8b32"},
       {"tag": "text", "text": " Merge main into HEAD — CI"}],
    ],
  })},
}


def test_extract_interactive_card_text():
  """Interactive cards (e.g. from other bots) should yield readable text
  instead of the opaque '[interactive]' placeholder."""
  text = _extract_message_text(_JENKINS_CARD)
  assert "FiveD iOS Build" in text
  assert "✅ Checkout" in text
  assert "79f8b32" in text
  assert "Merge main into HEAD" in text
  assert "[interactive]" not in text


@mock.patch("nemo.lark_channel.lark_api.get_message", return_value=_JENKINS_CARD)
def test_reply_to_other_bot_card_includes_card_text(mock_get):
  """User replies to a Jenkins/other bot card — nemo should see the
  card's actual text in the prompt, not just '[interactive]'."""
  ev = _make_event(parent_id="om_jenkins1")
  msg = _to_incoming(ev, token=TOKEN)
  assert "FiveD iOS Build" in msg.text
  assert "[interactive]" not in msg.text


# ---------------------------------------------------------------------------
# Interactive card recovery
# ---------------------------------------------------------------------------

# Real content of a nemo "Done ✓" card forwarded into a group (as delivered by
# Lark's message store via get_message / messages-list).
_DONE_CARD = {
  "msg_type": "interactive",
  "body": {"content": json.dumps({
    "title": "Done ✓",
    "elements": [[
      {"tag": "img", "image_key": "img_v3_02al_51fc04fa-c3f4-453e-b914-26358bf6e48h"},
      {"tag": "text", "text": " "},
      {"tag": "text", "text": ""},
    ]],
  })},
}

# Schema-2.0 shape — nemo's own card format sent through the card API.
_SCHEMA2_CARD = {
  "msg_type": "interactive",
  "body": {"content": json.dumps({
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {"title": {"tag": "plain_text", "content": "Shell done"}},
    "body": {"direction": "vertical", "elements": [
      {"tag": "markdown", "content": "`$ make build`"},
      {"tag": "hr"},
      {"tag": "column_set", "columns": [
        {"tag": "column", "elements": [
          {"tag": "button", "text": {"tag": "plain_text", "content": "Abort"}},
        ]},
      ]},
    ]},
  })},
}


def test_extract_interactive_card_schema2():
  """Schema-2.0 card → title from header + text from nested body blocks."""
  text = _extract_message_text(_SCHEMA2_CARD)
  assert text == "Shell done\n`$ make build`\nAbort"


@mock.patch("nemo.lark_channel.lark_api.get_message", return_value=_DONE_CARD)
def test_interactive_forwarded_card_placeholder_recovers_text(mock_get):
  """A forwarded nemo card arrives from the relay as text='[interactive
  message]' (older relay without an interactive branch). The daemon must
  re-fetch via get_message and present the card's real text to the model."""
  ev = _make_event(msg_type="interactive", text="[interactive message]")
  msg = _to_incoming(ev, token=TOKEN)
  assert "Done ✓" in msg.text
  assert "[interactive message]" not in msg.text
  mock_get.assert_called_once()


@mock.patch("nemo.lark_channel.lark_api.get_message", return_value=_DONE_CARD)
def test_interactive_forwarded_card_empty_recovers_text(mock_get):
  """Direct event path delivers empty text for interactive — same recovery."""
  ev = _make_event(msg_type="interactive", text="")
  msg = _to_incoming(ev, token=TOKEN)
  assert "Done ✓" in msg.text
  mock_get.assert_called_once()


@mock.patch("nemo.lark_channel.lark_api.get_message",
            side_effect=lambda *a, **k: _SCHEMA2_CARD)
def test_interactive_card_relay_text_is_superseded_by_the_original(mock_get):
  """A relay-extracted card text is the lossy snapshot, not the body.

  The relay walks the event body, and a FORWARDED card's event body is the
  rendered snapshot — a title plus an ``[image]`` placeholder. Trusting that
  text handed the model "Done ✓\n[image]" and none of the card's content
  (2026-12-11, oc_9db72…). The original card JSON is the only shape with the
  body, so it is fetched even when the incoming text looks non-empty.
  """
  ev = _make_event(msg_type="interactive", text="Done ✓\n[image]")
  msg = _to_incoming(ev, token=TOKEN)
  assert "`$ make build`" in msg.text
  mock_get.assert_called_once_with(
    TOKEN, "om_msg1", card_msg_content_type="user_card_content")


@mock.patch("nemo.lark_channel.lark_api.get_message",
            side_effect=urllib.error.URLError("boom"))
def test_interactive_placeholder_get_message_fails_keeps_placeholder(mock_get):
  """If the get_message re-fetch fails, degrade gracefully (keep placeholder)."""
  ev = _make_event(msg_type="interactive", text="[interactive message]")
  msg = _to_incoming(ev, token=TOKEN)
  assert msg.text == "[interactive message]"


def _original_vs_lossy(token, message_id, *, card_msg_content_type=None):
  """Emulate Lark: a card body is only reachable with user_card_content.

  Without the parameter Lark returns the received-message shape (a title and
  image placeholders), which is exactly what ``_DONE_CARD`` looks like.
  """
  if card_msg_content_type == "user_card_content":
    return _SCHEMA2_CARD
  return _DONE_CARD


@mock.patch("nemo.lark_channel.lark_api.get_message",
            side_effect=_original_vs_lossy)
def test_a_forwarded_card_snapshot_is_replaced_by_the_card_body(mock_get):
  """The exact reported shape: a title plus ``[image]`` from the relay, with
  the real body only behind user_card_content."""
  ev = _make_event(msg_type="interactive", text="💬 btw\n[image]")
  msg = _to_incoming(ev, token=TOKEN)
  assert "`$ make build`" in msg.text
  assert "[image]" not in msg.text


@mock.patch("nemo.lark_channel.lark_api.get_message",
            side_effect=_original_vs_lossy)
def test_interactive_recovery_asks_for_the_original_card_json(mock_get):
  """Recovering a forwarded card must request the JSON that was sent.

  The default shape carries no body, so the recovered prompt was just a
  title (the "Done ✓" card below the one being quoted). Ask for
  user_card_content and the body text comes back.
  """
  ev = _make_event(msg_type="interactive", text="[interactive message]")
  msg = _to_incoming(ev, token=TOKEN)
  assert "`$ make build`" in msg.text
  assert mock_get.call_args.kwargs["card_msg_content_type"] == "user_card_content"


@mock.patch("nemo.lark_channel.lark_api.get_message",
            side_effect=_original_vs_lossy)
def test_reply_parent_card_uses_the_original_card_json(mock_get):
  """Quoting a bot card (DB miss) must yield its body, not just its title."""
  ev = _make_event(parent_id="om_card_x")
  msg = _to_incoming(ev, token=TOKEN)
  assert "`$ make build`" in msg.text
  assert mock_get.call_args.kwargs["card_msg_content_type"] == "user_card_content"


def test_control_the_lossy_card_shape_carries_no_body_text():
  """Permanent control: without user_card_content the body is genuinely gone.

  This is why the parameter exists — extracting from the default shape can
  only ever recover a title, so a test that passes on ``_DONE_CARD`` alone
  would not prove the fix.
  """
  text = _extract_message_text(_DONE_CARD)
  assert "Done ✓" in text
  assert "make build" not in text


# --- Large cards are referenced by path, not pasted ------------------------

_BIG_CARD_TAIL = "TAIL-LARGE-CARD-77c"


def _big_card_item() -> dict:
  return {
    "msg_type": "interactive",
    "body": {"content": json.dumps({
      "schema": "2.0",
      "header": {"title": {"tag": "plain_text", "content": "Done ✓"}},
      "body": {"elements": [
        {"tag": "markdown", "content": "x" * 1200 + _BIG_CARD_TAIL},
      ]},
    }, ensure_ascii=False)},
  }


@mock.patch("nemo.lark_channel.lark_api.get_message")
def test_reply_to_a_large_card_injects_a_file_reference(
    mock_get, tmp_path, monkeypatch):
  """Quoting a big bot card must point at a file, not paste 1.2 KB+ of it."""
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  mock_get.return_value = _big_card_item()
  ev = _make_event(parent_id="om_bigcard")
  msg = _to_incoming(ev, token=TOKEN)
  assert "Full card text:" in msg.text
  assert _BIG_CARD_TAIL not in msg.text
  assert (tmp_path / "oc_123" / "om_bigcard.md").exists()


@mock.patch("nemo.lark_channel.lark_api.get_message")
def test_forwarded_large_card_recovers_a_file_reference(
    mock_get, tmp_path, monkeypatch):
  """The forwarded card itself is also materialised, not inlined whole."""
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  mock_get.return_value = _big_card_item()
  ev = _make_event(msg_type="interactive", text="[interactive message]")
  msg = _to_incoming(ev, token=TOKEN)
  assert "Full card text:" in msg.text
  assert _BIG_CARD_TAIL not in msg.text
  assert (tmp_path / "oc_123" / "om_msg1.md").exists()


@mock.patch("nemo.lark_channel.lark_api.get_message")
def test_a_recovered_large_card_materialises_the_body_not_a_nested_reference(
    mock_get, tmp_path, monkeypatch):
  """The file `Full card text:` points at must hold the card, not the reference.

  ``card_reference`` already applies the size policy. Running ``text_reference``
  over its output a second time overwrote the body file with the reference
  text, so following the promised path produced another ``Full card text:``
  sentence and no card content (2026-12-11, oc_9db72…).
  """
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  mock_get.return_value = _big_card_item()
  ev = _make_event(msg_type="interactive", text="[interactive message]")
  _to_incoming(ev, token=TOKEN)
  body = (tmp_path / "oc_123" / "om_msg1.md").read_text(encoding="utf-8")
  assert _BIG_CARD_TAIL in body
  assert not body.lstrip().startswith("Lark card — reference content")


def test_control_double_applying_the_size_policy_loses_the_card_body(
    tmp_path, monkeypatch):
  """Control for the test above: the pre-fix composition (card_reference then
  text_reference) leaves the reference — not the card — in the .md."""
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  item = _big_card_item()
  reference = card_doc.card_reference(
    item, chat_id="oc_123", message_id="om_msg1")
  assert _BIG_CARD_TAIL not in reference
  card_doc.text_reference(reference, chat_id="oc_123", message_id="om_msg1")
  body = (tmp_path / "oc_123" / "om_msg1.md").read_text(encoding="utf-8")
  assert _BIG_CARD_TAIL not in body
  assert "Lark card — reference content" in body


@mock.patch("nemo.lark_channel.lark_api.get_message",
            side_effect=urllib.error.URLError("boom"))
def test_a_relay_delivered_large_card_becomes_a_file_reference(
    mock_get, tmp_path, monkeypatch):
  """When the original card cannot be fetched, the relay text is the
  fallback — and the size policy must still apply to it."""
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  ev = _make_event(msg_type="interactive", text="x" * 1200 + _BIG_CARD_TAIL)
  msg = _to_incoming(ev, token=TOKEN)
  assert "Full card text:" in msg.text
  assert _BIG_CARD_TAIL not in msg.text
  assert (tmp_path / "oc_123" / "om_msg1.md").exists()


@mock.patch("nemo.lark_channel.lark_api.get_message")
def test_a_truncated_db_quote_does_not_block_the_refetch(mock_get, tmp_path,
                                                         monkeypatch):
  """When the DB copy is unusable (None) Lark is asked for the original."""
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  mock_get.return_value = _big_card_item()
  ev = _make_event(parent_id="om_bigcard")
  msg = _to_incoming(ev, token=TOKEN, parent_lookup=lambda _mid: None)
  assert "Full card text:" in msg.text
  mock_get.assert_called_once_with(
    TOKEN, "om_bigcard", card_msg_content_type="user_card_content")


# ---------------------------------------------------------------------------
# Plain text — no enrichment
# ---------------------------------------------------------------------------

def test_plain_text_no_enrichment():
  """Plain text event with no file/image/parent should pass through unchanged."""
  ev = _make_event(msg_type="text", text="just a message")
  msg = _to_incoming(ev, token=TOKEN)
  assert msg.text == "just a message"
  assert msg.chat_id == "oc_123"
  assert msg.sender_id == "ou_user1"


# ---------------------------------------------------------------------------
# is_internal round trip — /session recall injects a synthetic message with
# is_internal=True so the main loop skips its auth/mention filters. The flag
# must survive push_back -> next_event -> _to_incoming or the injected recall
# message gets dropped and the user never gets a summary.
# ---------------------------------------------------------------------------

def test_to_incoming_preserves_is_internal():
  ev = _make_event(text="recall me", is_internal=True)
  msg = _to_incoming(ev, token="")
  assert msg.is_internal is True


def test_push_back_round_trip_preserves_is_internal():
  ch = LarkChannel.__new__(LarkChannel)
  ch.chat_id = "oc_recall"
  ch.credentials = {"app_id": "cli_x", "app_secret": "s"}
  ch.parent_lookup = None
  ch._chat_mode = ""
  ch._reply_anchor = ""
  ch._events = LarkEventStream("cli_x", "s")  # queue is ready without start()
  injected = IncomingMessage(
    event_type="im.message.receive_v1",
    chat_id="oc_recall",
    sender_id="",  # synthetic — no real user
    message_id="recall_abc",
    msg_type="text",
    text="[Nemo recall] summarize this transcript",
    create_time="1",
    is_internal=True,
  )
  ch.push_back(injected)
  with mock.patch(
      "nemo.lark_channel.lark_auth.get_token", return_value="t-fake"):
    received = asyncio.run(ch.receive(timeout=1))
  assert received is not None
  assert received.is_internal is True
  assert received.text == "[Nemo recall] summarize this transcript"
  assert received.message_id == "recall_abc"


def test_push_back_preserves_command_follow_up_and_sender():
  ch = LarkChannel.__new__(LarkChannel)
  ch.chat_id = "oc_group"
  ch.parent_lookup = None
  ch._chat_mode = ""
  ch._events = LarkEventStream("cli_x", "s")
  message = IncomingMessage(
    event_type="im.message.receive_v1", chat_id="oc_group", sender_id="ou_user",
    message_id="om_queue", msg_type="text", text="follow-up", is_command_follow_up=True,
  )
  ch.push_back(message)
  with mock.patch.object(LarkChannel, "token", "t-fake"):
    received = asyncio.run(ch.receive(timeout=1))
  assert received is not None
  assert received.is_command_follow_up
  assert not received.is_internal
  assert received.sender_id == "ou_user"
  assert received.text == "follow-up"


def test_receive_skips_helper_probe_on_plain_text():
  """receive() only reads the vision-helper config when media is attached — a
  plain text message must not trigger the config read (the standing note lives
  in the system prompt, so the channel has no reason to probe here)."""
  ch = LarkChannel.__new__(LarkChannel)
  ch.chat_id = "oc_x"
  ch.credentials = {"app_id": "cli_x", "app_secret": "s"}
  ch.parent_lookup = None
  ch._chat_mode = ""
  ch._reply_anchor = ""
  ch._model_sees_images = False
  ch._model_sees_video = False
  ch._events = LarkEventStream("cli_x", "s")
  ch._events.push_back(_make_event(msg_type="text", text="看一下 https://a/b"))
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.vision_cli.helper_available") as helper:
    received = asyncio.run(ch.receive(timeout=1))
  helper.assert_not_called()
  assert received is not None
  assert "nemo-vision" not in received.text


# ---------------------------------------------------------------------------
# No token — no enrichment attempted
# ---------------------------------------------------------------------------

@mock.patch("nemo.lark_channel.lark_api.download_file")
@mock.patch("nemo.lark_channel.lark_api.download_image")
@mock.patch("nemo.lark_channel.lark_api.get_message")
def test_no_token_skips_enrichment(mock_get, mock_img, mock_file):
  ev = _make_event(
    msg_type="file", file_key="fk_1", file_name="a.pdf",
    image_key="ik_1", parent_id="om_parent1", text="raw",
  )
  msg = _to_incoming(ev, token="")
  mock_file.assert_not_called()
  mock_img.assert_not_called()
  mock_get.assert_not_called()
  assert msg.text == "raw"


# ---------------------------------------------------------------------------
# _extract_message_text helper
# ---------------------------------------------------------------------------

def test_extract_text_message():
  msg = {"msg_type": "text", "body": {"content": json.dumps({"text": "hi"})}}
  assert _extract_message_text(msg) == "hi"


def test_extract_file_message():
  msg = {"msg_type": "file", "body": {"content": json.dumps({"file_name": "doc.pdf"})}}
  result = _extract_message_text(msg)
  assert "doc.pdf" in result


def test_extract_image_message():
  msg = {"msg_type": "image", "body": {"content": json.dumps({})}}
  assert _extract_message_text(msg) == "[image]"


def test_extract_post_message():
  content = {"zh_cn": {"title": "Hello", "content": [
    [{"text": "line one"}, {"tag": "img", "image_key": "ik_1"}],
    [{"text": "line two"}],
  ]}}
  msg = {"msg_type": "post", "body": {"content": json.dumps(content)}}
  result = _extract_message_text(msg)
  assert "line one" in result
  assert "[image]" in result
  assert "line two" in result
  assert "Hello" in result


def test_extract_post_direct_content():
  """Post with content directly (not locale-keyed)."""
  content = {"content": [[{"text": "direct text"}]]}
  msg = {"msg_type": "post", "body": {"content": json.dumps(content)}}
  result = _extract_message_text(msg)
  assert "direct text" in result


def test_extract_unknown_type():
  msg = {"msg_type": "sticker", "body": {"content": "{}"}}
  assert _extract_message_text(msg) == "[sticker]"


def test_extract_empty_msg_type():
  msg = {"msg_type": "", "body": {"content": "{}"}}
  assert _extract_message_text(msg) == ""


def test_extract_missing_body():
  msg = {"msg_type": "text"}
  result = _extract_message_text(msg)
  # Should not crash; body defaults to {}
  assert isinstance(result, str)


# ---------------------------------------------------------------------------
# Topic-chat routing (chat_mode="topic")
# ---------------------------------------------------------------------------

def _build_topic_channel() -> LarkChannel:
  """Construct a LarkChannel without running start() so unit tests
  can exercise topic routing without touching real credentials."""
  ch = LarkChannel.__new__(LarkChannel)
  ch.chat_id = "oc_topic"
  ch.credentials = {"app_id": "cli_x", "app_secret": "s"}
  ch._events = None
  ch.parent_lookup = None
  ch._chat_mode = "topic"
  ch._reply_anchor = ""
  return ch


def test_send_card_routes_to_reply_in_topic():
  """In topic mode with an anchor, send_card must use reply_card with
  reply_in_thread=True so the card lands in the current topic."""
  ch = _build_topic_channel()
  ch._reply_anchor = "om_user_msg"
  card = {"title": "hi"}
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_api.reply_card",
                  return_value="om_bot_msg") as mock_reply, \
       mock.patch("nemo.lark_channel.lark_api.send_card") as mock_send:
    result = asyncio.run(ch.send_card("oc_topic", card))
  assert result == "om_bot_msg"
  mock_reply.assert_called_once_with("t", "om_user_msg", card, True)
  mock_send.assert_not_called()


def test_send_text_routes_to_reply_in_topic():
  ch = _build_topic_channel()
  ch._reply_anchor = "om_user_msg"
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_api.reply_message",
                  return_value="om_bot_msg") as mock_reply, \
       mock.patch("nemo.lark_channel.lark_api.send_text") as mock_send:
    result = asyncio.run(ch.send_text("oc_topic", "hello"))
  assert result == "om_bot_msg"
  mock_reply.assert_called_once_with("t", "om_user_msg", "hello", True)
  mock_send.assert_not_called()


@pytest.mark.parametrize("anchor, source, expected", [
  ("om_fork", "om_user", "om_fork"), ("", "om_user", "om_user"),
])
def test_marked_code_posts_to_the_turns_thread(anchor, source, expected):
  ch = _build_topic_channel()
  ch._reply_anchor = "om_latest_unrelated_message"
  original = ["Explanation\n\n```diff post\n-old\n+new\n```", "Second answer"]
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch.object(lark_api, "reply_post") as reply, \
       mock.patch.object(lark_api, "send_post") as send:
    rendered = asyncio.run(ch.deliver_reply_artifacts(
      ch.chat_id, original, thread_anchor=anchor, source_message_id=source))
  reply.assert_called_once_with("t", expected, "```diff\n-old\n+new\n```")
  send.assert_not_called()
  assert rendered.parts == ["Explanation\n\n_Code sent in a separate message._", "Second answer"]


def test_ordinary_and_quoted_code_stay_in_the_card():
  ch = _build_topic_channel()
  original = ["```diff\n-old\n+new\n```\n\n````md\n```diff post\nexample\n```\n````"]
  with mock.patch.object(lark_api, "send_post") as send, \
       mock.patch.object(lark_api, "reply_post") as reply:
    assert asyncio.run(ch.deliver_reply_artifacts(ch.chat_id, original)).parts == original
  send.assert_not_called()
  reply.assert_not_called()


def test_post_fence_stays_open_across_markdown_fences_in_diff_context():
  ch = _build_topic_channel()
  original = ["```diff post\n ```python\n-print(1)\n+print(2)\n ```\n```"]
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch.object(lark_api, "reply_post") as reply:
    asyncio.run(ch.deliver_reply_artifacts(ch.chat_id, original, source_message_id="om_user"))
  reply.assert_called_once_with(
    "t", "om_user", "````diff\n ```python\n-print(1)\n+print(2)\n ```\n````")


@pytest.mark.parametrize("mode, anchor, expected", [
  ("group", "", ""), ("topic", "", "om_user"), ("group", "om_fork", "om_fork"),
])
def test_visualize_fence_sends_fixed_card_in_the_turn_scope(tmp_path, mode, anchor, expected):
  ch = _build_topic_channel()
  ch._chat_mode = mode
  ch._reply_anchor = "om_latest_unrelated"
  (tmp_path / "timer.html").write_text("<button>Start</button>")
  image = b"thumbnail fixture"
  (tmp_path / "timer.png").write_bytes(image)
  data = {"path": "timer.html", "title": "90 秒倒计时", "thumbnail": "timer.png",
          "thumbnail_alt": "1:30，待开始", "description": "打开后点开始。",
          "button_label": "打开倒计时"}
  block = f"```visualize\n{json.dumps(data)}\n```"
  parts = [f"Above\n{block}\nBelow", block]

  def upload(token, path):
    assert token == "t"
    assert Path(path).read_bytes() == image
    return "img_timer"

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch.object(lark_api, "upload_image", side_effect=upload) as uploaded, \
       mock.patch.object(lark_api, "reply_card", return_value="om_preview") as reply, \
       mock.patch.object(lark_api, "send_card", return_value="om_preview") as send:
    rendered = asyncio.run(ch.deliver_reply_artifacts(
      ch.chat_id, parts, working_dir=str(tmp_path),
      thread_anchor=anchor, source_message_id="om_user"))
  if expected:
    send.assert_not_called()
    reply.assert_called_once()
    _, destination, card, threaded = reply.call_args.args
    assert (destination, threaded) == (expected, True)
  else:
    reply.assert_not_called()
    send.assert_called_once()
    _, destination, card = send.call_args.args
    assert destination == ch.chat_id
  assert card["schema"] == "2.0"
  assert card["config"]["width_mode"] == "compact"
  assert card["header"]["template"] == "blue"
  assert card["header"]["title"]["content"] == "90 秒倒计时"
  assert "icon" not in card["header"]
  row, button, browser_link = card["body"]["elements"]
  image_column, description_column = row["columns"]
  assert image_column["elements"][0]["img_key"] == "img_timer"
  assert image_column["elements"][0]["alt"]["content"] == "1:30，待开始"
  assert description_column["elements"][0]["text"]["content"] == "打开后点开始。"
  assert (button["tag"], button["type"], button["width"]) == ("button", "primary", "fill")
  assert button["text"]["content"] == "打开倒计时"
  action = button["behaviors"][0]
  assert action["type"] == "open_url"
  assert action["pc_url"].startswith("https://applink.larksuite.com/")
  assert browser_link["content"] == f"[Open in browser]({action['default_url']})"
  assert browser_link["i18n_content"]["zh_cn"].startswith("[在浏览器打开](https://livecodes.io/")
  uploaded.assert_called_once()
  assert rendered.parts == ["Above\n\nBelow", ""]
  assert rendered.finalized_card is None


def test_control_when_preview_card_cannot_send_reply_has_only_markdown_links(tmp_path):
  ch = _build_topic_channel()
  (tmp_path / "timer.html").write_text("<button>Start</button>")
  block = '```visualize\n{"path":"timer.html","title":"Countdown"}\n```'
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch.object(lark_api, "reply_card", side_effect=RuntimeError("rejected")) as reply:
    rendered = asyncio.run(ch.deliver_reply_artifacts(
      ch.chat_id, [block], working_dir=str(tmp_path), source_message_id="om_user"))
  reply.assert_called_once()
  assert rendered.parts[0].startswith("[Countdown](https://applink.larksuite.com/")
  assert " · [Browser](https://livecodes.io/" in rendered.parts[0]
  assert "timer.html" not in rendered.parts[0]
  assert rendered.finalized_card is None


def test_control_when_turn_card_cannot_become_the_preview_keeps_link_in_reply(tmp_path):
  ch = _build_topic_channel()
  (tmp_path / "timer.html").write_text("<button>Start</button>")
  block = '```visualize\n{"path":"timer.html","title":"Countdown"}\n```'
  ref = CardRef("om_working", "card_entity", "om_user")
  with mock.patch.object(ch, "update_turn_card", side_effect=RuntimeError("rejected")) as update, \
       mock.patch.object(lark_api, "reply_card") as reply:
    delivery = asyncio.run(ch.deliver_reply_artifacts(
      ch.chat_id, [block], working_dir=str(tmp_path), turn_card=ref, thread_anchor=ref.anchor))
  update.assert_awaited_once()
  assert update.call_args.args[0] == ref
  assert update.call_args.kwargs == {"force": True}
  reply.assert_not_called()
  assert delivery.parts[0].startswith("[Countdown](https://applink.larksuite.com/")
  assert delivery.finalized_card is None


def test_thumbnail_outside_workspace_does_not_leave_the_workspace(tmp_path):
  ch = _build_topic_channel()
  workspace = tmp_path / "project"
  workspace.mkdir()
  (workspace / "timer.html").write_text("<button>Start</button>")
  (tmp_path / "outside.png").write_bytes(b"image")
  block = ('```visualize\n{"path":"timer.html","thumbnail":"../outside.png",'
           '"description":"Start the timer."}\n```')
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch.object(lark_api, "upload_image") as upload, \
       mock.patch.object(lark_api, "reply_card", return_value="om_preview") as reply:
    delivery = asyncio.run(ch.deliver_reply_artifacts(
      ch.chat_id, [block], working_dir=str(workspace), source_message_id="om_user"))
  upload.assert_not_called()
  reply.assert_called_once()
  card = reply.call_args.args[2]
  assert [element["tag"] for element in card["body"]["elements"]] == ["div", "button", "markdown"]
  assert card["header"]["icon"]["tag"] == "standard_icon"
  assert delivery.finalized_card.message_id == "om_preview"
  assert delivery.parts == [""]


def test_visualize_fence_is_preserved_in_examples_and_hidden_during_streaming(tmp_path):
  ch = _build_topic_channel()
  block = '```visualize\n{"path":"private.html"}\n```'
  example = f"````markdown\n{block}\n````"
  incomplete = block.removesuffix("```")
  assert cards.entity_answer_content("Answer\n" + incomplete) == (
    "Answer\nPreparing interactive preview…")
  assert cards.entity_answer_content(example) == example
  with mock.patch.object(lark_api, "send_card") as send, \
       mock.patch.object(lark_api, "reply_card") as reply:
    rendered = asyncio.run(ch.deliver_reply_artifacts(
      ch.chat_id, [example, incomplete, block],
      working_dir=str(tmp_path), source_message_id="om_user"))
  assert rendered.parts[0] == example
  assert rendered.parts[1] == "Interactive preview unavailable (invalid reference)."
  assert rendered.parts[2] == "Interactive preview unavailable (HTML file could not be read)."
  send.assert_not_called()
  reply.assert_not_called()


def test_send_card_plain_in_topic_without_anchor():
  """Before any user message arrives (e.g. startup card), send_card
  must not try to reply — it falls back to the plain send endpoint so
  the card creates a fresh topic instead of crashing."""
  ch = _build_topic_channel()
  card = {"title": "nemo up"}
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_start") as mock_send, \
       mock.patch("nemo.lark_channel.lark_api.reply_card") as mock_reply:
    result = asyncio.run(ch.send_card("oc_topic", card))
  assert result == "om_start"
  mock_send.assert_called_once_with("t", "oc_topic", card)
  mock_reply.assert_not_called()


def _make_http_error(code: int) -> urllib.error.HTTPError:
  return urllib.error.HTTPError(
    "https://test/url", code, "Forbidden", hdrs=None, fp=None)  # type: ignore[arg-type]


def _make_edge_403(request_id: str = "") -> urllib.error.HTTPError:
  """A 403 as returned by the edge/CDN (e.g. volc-dcdn): non-JSON body, and
  by default no Lark X-Request-Id — the signal that it never reached Lark."""
  import io
  from email.message import Message
  from nemo.lark import api
  hdrs = Message()
  hdrs["Server"] = "volc-dcdn"
  if request_id:
    hdrs["X-Request-Id"] = request_id
  orig = urllib.error.HTTPError(
    "https://x/url", 403, "Forbidden", hdrs,
    io.BytesIO(b"<html>forbidden</html>"))
  return api.HTTPErrorWithBody(orig, "<html>forbidden</html>")


async def _async_noop(*_a: object, **_k: object) -> None:
  """Stand-in for asyncio.sleep so backoff retries don't slow tests."""
  return None


def test_update_card_retries_on_http_403():
  """HTTP 403 should invalidate token and retry once with fresh token."""
  ch = _build_topic_channel()
  ch._chat_mode = "group"
  call_count = 0

  def fake_update(_token, _msg_id, _card):
    nonlocal call_count
    call_count += 1
    if call_count == 1:
      raise _make_http_error(403)

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as mock_invalidate, \
       mock.patch("nemo.lark_channel.lark_api.update_card", side_effect=fake_update):
    asyncio.run(ch.update_card("om_1", {"title": "x"}))
  assert call_count == 2
  mock_invalidate.assert_called_once()


def test_update_card_falls_back_to_new_card_when_refresh_fails():
  """If token refresh doesn't fix 403, send as a new card instead of
  surfacing the error — the user still sees the response. The new
  message_id is returned so callers can retarget subsequent updates."""
  ch = _build_topic_channel()
  ch._chat_mode = "group"

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_http_error(403)), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_new") as mock_send:
    new_id = asyncio.run(ch.update_card("om_old", {"title": "x"}))
  mock_send.assert_called_once()
  assert new_id == "om_new"


def test_update_card_logs_edge_body_on_403():
  """The 403 fallback logs the edge response (body + request id + Server) so
  a transient CDN/WAF 403 is distinguishable from a real permission error."""
  import io
  from email.message import Message
  from nemo.lark import api

  ch = _build_topic_channel()
  ch._chat_mode = "group"

  hdrs = Message()
  hdrs["X-Request-Id"] = "req-xyz"
  hdrs["Server"] = "volc-dcdn"
  orig = urllib.error.HTTPError(
    "https://x/url", 403, "Forbidden", hdrs, io.BytesIO(b"<html>forbidden</html>"))
  err = api.HTTPErrorWithBody(orig, "<html>forbidden</html>")

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.lark_api.update_card", side_effect=err), \
       mock.patch("nemo.lark_channel.lark_api.send_card", return_value="om_new"), \
       mock.patch("nemo.lark_channel.log.warning") as warn:
    new_id = asyncio.run(ch.update_card("om_old", {"title": "x"}))

  assert new_id == "om_new"
  warn.assert_called_once()
  rendered = warn.call_args.args[0] % warn.call_args.args[1:]
  assert "req-xyz" in rendered
  assert "volc-dcdn" in rendered
  assert "forbidden" in rendered


def test_update_card_edge_403_retries_same_card_no_new_card():
  """A transient edge/CDN 403 (no Lark X-Request-Id) must retry the SAME
  message id and, once the gateway clears, keep editing in place — NOT spawn
  a duplicate card. This is the volc-dcdn blip that split turns into new cards.
  """
  ch = _build_topic_channel()
  ch._chat_mode = "group"
  calls = 0

  def fake_update(_token, _msg_id, _card):
    nonlocal calls
    calls += 1
    if calls <= 2:  # blip blocks the first two attempts, then clears
      raise _make_edge_403()

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=fake_update), \
       mock.patch("nemo.lark_channel.lark_api.send_card") as mock_send, \
       mock.patch("nemo.lark_channel.lark_api.reply_card") as mock_reply:
    new_id = asyncio.run(ch.update_card("om_orig", {"title": "x"}))

  assert new_id == "om_orig"        # same card retained
  mock_send.assert_not_called()     # no duplicate card
  mock_reply.assert_not_called()


def test_update_card_genuine_lark_403_skips_retry_and_falls_back():
  """A 403 carrying a real Lark X-Request-Id is a genuine rejection (e.g.
  message too old / permission lost): fall back to a new card immediately,
  without burning the edge-403 retry window."""
  ch = _build_topic_channel()
  ch._chat_mode = "group"

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep") as mock_sleep, \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_edge_403(request_id="req-real")), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_new") as mock_send:
    new_id = asyncio.run(ch.update_card("om_old", {"title": "x"}))

  assert new_id == "om_new"
  mock_send.assert_called_once()
  mock_sleep.assert_not_called()    # no retry window for a genuine Lark 403


def test_update_card_topic_fallback_replies_to_failed_card():
  """In topic chats the fallback card must reply to the failed message,
  not to self._reply_anchor (which may have drifted)."""
  ch = _build_topic_channel()
  ch._reply_anchor = "om_newer_inbound"  # drifted since old card was posted

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_http_error(403)), \
       mock.patch("nemo.lark_channel.lark_api.reply_card",
                  return_value="om_new") as mock_reply, \
       mock.patch("nemo.lark_channel.lark_api.send_card") as mock_send:
    new_id = asyncio.run(ch.update_card("om_original", {"title": "x"}))
  assert new_id == "om_new"
  # Anchored to the FAILED card, not the drifted _reply_anchor.
  mock_reply.assert_called_once_with("t", "om_original", {"title": "x"}, True)
  mock_send.assert_not_called()


def test_update_card_returns_input_id_on_success():
  """When update succeeds in-place, the input message_id is returned."""
  ch = _build_topic_channel()
  ch._chat_mode = "group"

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_api.update_card"):
    result = asyncio.run(ch.update_card("om_1", {"title": "x"}))
  assert result == "om_1"


def test_update_card_propagates_non_auth_http_errors():
  """Non-auth HTTP errors (500 etc.) must propagate — no fallback."""
  ch = _build_topic_channel()
  ch._chat_mode = "group"

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_http_error(500)), \
       mock.patch("nemo.lark_channel.lark_api.send_card") as mock_send:
    try:
      asyncio.run(ch.update_card("om_1", {"title": "x"}))
      assert False, "expected HTTPError to propagate"
    except urllib.error.HTTPError as e:
      assert e.code == 500
  mock_send.assert_not_called()


def _progress_channel() -> LarkChannel:
  ch = _build_topic_channel()
  ch._chat_mode = "group"
  return ch


def test_progress_card_edge_403_drops_refresh_instead_of_posting_duplicate():
  """A persistent edge 403 on a WORKING card must NOT spawn a replacement.

  The working card is re-rendered on every event, so dropping the refresh
  loses nothing. Posting a replacement is what turned a single turn into five
  separate "Working…" cards during a one-minute volc-dcdn block
  (2026-11-15, oc_9d7ad8e2…).
  """
  ch = _progress_channel()

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_edge_403()), \
       mock.patch("nemo.lark_channel.lark_api.send_card") as mock_send, \
       mock.patch("nemo.lark_channel.lark_api.reply_card") as mock_reply:
    result = asyncio.run(
      ch.update_progress_card("om_working", {"title": "Working"}))

  assert result == "om_working"     # same card retained
  mock_send.assert_not_called()     # no duplicate "Working…" card
  mock_reply.assert_not_called()


def test_control_progress_card_delegating_to_update_card_posts_duplicate():
  """Control for the progress-card tests above: the PRE-FIX behaviour
  (working-card refreshes were plain ``update_card`` calls) posts a
  replacement card on an edge 403. This pins that those assertions actually
  discriminate — they fail against the old behaviour."""
  ch = _progress_channel()

  async def _legacy_progress(self, message_id, card):
    return await LarkChannel.update_card(self, message_id, card)

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch.object(
         LarkChannel, "update_progress_card", _legacy_progress), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_edge_403()), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_new") as mock_send:
    result = asyncio.run(
      ch.update_progress_card("om_working", {"title": "Working"}))

  assert result == "om_new"          # old behaviour: a duplicate card
  mock_send.assert_called_once()


def test_progress_card_park_skips_http_inside_cooldown():
  """Once an edge 403 parks a working card, refreshes inside the cooldown must
  not even hit the network — a burst of progress events would otherwise each
  burn the full retry window."""
  ch = _progress_channel()
  update = mock.Mock(side_effect=_make_edge_403())

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.lark_api.update_card", update), \
       mock.patch("nemo.lark_channel.lark_api.send_card") as mock_send:
    first = asyncio.run(ch.update_progress_card("om_w", {"title": "a"}))
    calls_after_first = update.call_count
    second = asyncio.run(ch.update_progress_card("om_w", {"title": "b"}))

  assert first == second == "om_w"
  assert calls_after_first > 0
  assert update.call_count == calls_after_first   # parked: zero HTTP calls
  mock_send.assert_not_called()


def test_progress_card_genuine_lark_403_still_replaces():
  """A 403 carrying a real Lark X-Request-Id means the message itself is
  uneditable — the one case where a working card must be replaced."""
  ch = _progress_channel()

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=_make_edge_403(request_id="req-real")), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_new") as mock_send:
    result = asyncio.run(ch.update_progress_card("om_old", {"title": "x"}))

  assert result == "om_new"
  mock_send.assert_called_once()


def test_progress_card_park_clears_once_the_edge_block_lifts():
  """The park must expire: after the cooldown a successful refresh resumes
  normal editing and clears the park."""
  ch = _progress_channel()
  clock = {"t": 1000.0}
  blocked = {"on": True}
  calls: list[str] = []

  def fake_update(_token, msg_id, _card):
    calls.append(msg_id)
    if blocked["on"]:
      raise _make_edge_403()

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch(
         "nemo.lark_channel.time.monotonic",
         side_effect=lambda: clock["t"]), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  side_effect=fake_update):
    asyncio.run(ch.update_progress_card("om_w", {"title": "a"}))
    parked_calls = len(calls)
    assert ch._edge_park[1] == "om_w"

    # Still inside the cooldown: no HTTP at all.
    asyncio.run(ch.update_progress_card("om_w", {"title": "b"}))
    assert len(calls) == parked_calls

    # Block lifts; the park expires and the next refresh goes through.
    blocked["on"] = False
    clock["t"] += EDGE_403_COOLDOWN + 1
    asyncio.run(ch.update_progress_card("om_w", {"title": "c"}))
    assert len(calls) == parked_calls + 1
    assert ch._edge_park == (0.0, "")

    # ...and stays un-parked.
    asyncio.run(ch.update_progress_card("om_w", {"title": "d"}))
    assert len(calls) == parked_calls + 2


def test_send_card_plain_in_non_topic_chat():
  """Non-topic chats keep the existing behavior even when an anchor
  happens to be set — other code paths rely on plain sends."""
  ch = _build_topic_channel()
  ch._chat_mode = "group"
  ch._reply_anchor = "om_whatever"
  card = {"title": "x"}
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_sent") as mock_send, \
       mock.patch("nemo.lark_channel.lark_api.reply_card") as mock_reply:
    result = asyncio.run(ch.send_card("oc_topic", card))
  assert result == "om_sent"
  mock_send.assert_called_once()
  mock_reply.assert_not_called()


# ---------------------------------------------------------------------------
# Turn-card transport: the CardKit entity path (CARDKIT_PLAN.md Stage A2b1)
# ---------------------------------------------------------------------------
#
# ``Channel``'s defaults ARE the legacy transport; these tests pin that
# ``LarkChannel`` routes an ENTITY ref only through the entity writer and
# never through the legacy PATCH (G1: a legacy PATCH on an entity message
# destroys its element structure), and that every entity failure ends in a
# replacement card rather than a mixed-transport write.

from contextlib import nullcontext

from nemo.cards import (
  ThinkingStep,
  TIMELINE_ELEMENT_ID,
  _elapsed_title,
  build_entity_working_card,
  build_turn_card,
  timeline_header,
)
from nemo.channel import CardRef, PendingQuestion
from nemo.lark.cardkit import CardEntity, CardKitDegradedError


def _entity_channel(*, chat_mode: str = "group") -> LarkChannel:
  ch = _build_topic_channel()
  ch._chat_mode = chat_mode
  return ch


def test_oversized_voice_text_reply_is_split_under_its_source_message():
  ch = _entity_channel()
  text = "甲" * 3500 + "\n\n" + "乙" * 3500

  async def send():
    return [part async for part in ch.send_voice_text_reply(ch.chat_id, "om_typed", text)]

  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value=TOKEN), \
       mock.patch.object(lark_api, "reply_card") as card, \
       mock.patch.object(lark_api, "reply_message", side_effect=["om_first", "om_second"]) as reply:
    assert asyncio.run(send()) == [("om_first", "甲" * 3500), ("om_second", "乙" * 3500)]
  card.assert_not_called()
  assert reply.call_args_list == [
    mock.call(TOKEN, "om_typed", "甲" * 3500, True),
    mock.call(TOKEN, "om_typed", "乙" * 3500, True),
  ]


def _send_final_meeting_transcript(length):
  ch = _entity_channel(chat_mode="topic")
  ch._reply_anchor = "om_later_topic"
  source = IncomingMessage(chat_id=ch.chat_id, message_id="om_meeting_invite")
  utterance = "**你好**<at id=all></at>" + "甲" * length
  segments = [VoiceTranscriptEvent("user", utterance),
              VoiceTranscriptEvent("assistant", "听见了")]
  delivery = MeetingTranscriptDelivery()
  entity = mock.Mock(card_id="card_record")
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value=TOKEN), \
       mock.patch("nemo.lark_channel.CardEntity.create", return_value=entity) as create, \
       mock.patch.object(lark_api, "cardkit_send_entity_in_thread", return_value=("om_record", "omt_record")) as send, \
       mock.patch.object(lark_api, "reply_message") as reply:
    asyncio.run(ch.update_meeting_transcript(
      source, "https://vc.larksuite.com/j/870636296", 1767153600, segments,
      [], delivery=delivery, final=True, incomplete=True,
    ))

  send.assert_called_once_with(TOKEN, source.message_id, "card_record")
  reply.assert_not_called()
  assert delivery.new_messages == ["om_record"]
  return create.call_args.args[1], utterance


@pytest.mark.parametrize("length", [10, 3000])
def test_meeting_transcript_renders_unfolded_in_one_cardkit_reply(length):
  card, utterance = _send_final_meeting_transcript(length)
  assert card["header"]["title"]["content"] == "语音对话记录"
  details, status, user, body, nemo, answer = card["body"]["elements"]
  assert "870636296" in details["text"]["content"]
  assert "中断" in status["content"]
  assert user["content"] == "<font color='grey'>**会议方**</font>"
  assert nemo["content"] == "<font color='blue'>**Nemo**</font>"
  assert body == {"tag": "div", "text": {"tag": "plain_text", "content": utterance}}
  assert answer == {"tag": "div", "text": {"tag": "plain_text", "content": "听见了"}}


def test_control_folded_meeting_transcript_hides_the_reply_text(monkeypatch):
  def build_folded_card(*args, **kwargs):
    card = cards.build_meeting_transcript_card(*args, **kwargs)
    elements = card["body"]["elements"]
    elements[2:] = [{
      "tag": "collapsible_panel",
      "expanded": False,
      "header": {"title": {"tag": "plain_text", "content": "展开转写"}},
      "elements": elements[2:],
    }]
    return card

  monkeypatch.setattr("nemo.lark_channel.build_meeting_transcript_card", build_folded_card)
  card, utterance = _send_final_meeting_transcript(10)
  *_, panel = card["body"]["elements"]
  assert "text" not in panel and panel["expanded"] is False
  assert panel["elements"][1]["text"]["content"] == utterance


def _work_card(
  *,
  status_notice: str = "",
  current_tool: str = "",
  compact_notice: str = "",
  steps: list[ThinkingStep] | None = None,
) -> dict:
  return build_entity_working_card(
    steps=steps or [],
    current_tool=current_tool,
    status_notice=status_notice,
    compact_notice=compact_notice,
  )


def _cardkit_ok():
  """No transport gate exists any more — the entity path is the only one.

  Kept as a named context manager so the many ``with`` blocks that used to
  patch the (deleted) capability gate read the same.
  """
  return contextlib.nullcontext()


def _card_patches(send_return: str = "om_e1"):
  """The patches that make an entity send succeed."""
  return (
    mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"),
    mock.patch("nemo.lark_channel.lark_auth.invalidate"),
    mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity",
               return_value=send_return),
  )


def _register_entity_card(ch: LarkChannel, card: dict) -> tuple[CardRef, mock.Mock]:
  """Send ``card`` through the entity path and return its ref + entity mock."""
  entity = mock.Mock()
  entity.card_id = "card_1"
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity):
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, card))
  assert ref.card_id == "card_1"
  return ref, entity


def test_send_turn_card_returns_an_entity_ref_and_registers_the_writer():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  assert ref == CardRef(message_id="om_e1", card_id="card_1")
  # The card is written EXACTLY as built: the Thinking panel on it is the
  # native collapsible_panel, and the stored render is what Lark received.
  assert ch._cardkit_entities["om_e1"] == (entity, card)


def test_the_elapsed_clock_patches_the_timeline_without_touching_the_preview():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  title = "Working for 4s"
  header = timeline_header(title)

  assert asyncio.run(ch.tick_entity_clock(ref, title)) is True

  entity.patch_element.assert_called_once_with(
    TIMELINE_ELEMENT_ID, {"header": header}, source="elapsed-clock")
  entity.update_whole.assert_not_called()
  entity.add_elements.assert_not_called()
  stored = ch._cardkit_entities["om_e1"][1]
  assert stored["body"]["elements"][0]["header"] == header
  assert _entity_answer_text(stored) == " "


def test_progress_refresh_preserves_the_clock_and_preview():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  title = "Thinking for 4s"

  async def scenario():
    assert await ch.tick_entity_clock(ref, title, preview="recent preview")
    await ch.update_turn_card(ref, _work_card(current_tool="Read"))

  with _cardkit_ok():
    asyncio.run(scenario())

  entity.update_whole.assert_not_called()
  assert _patch_contents(entity) == ["recent preview"]
  stored = ch._cardkit_entities[ref.message_id][1]
  assert stored["body"]["elements"][0]["header"] == timeline_header(title)
  assert _entity_answer_text(stored) == "recent preview"


def _tick_with_answer_summary():
  channel = _entity_channel()
  working = build_entity_working_card(summary="检查首页预览", has_tool_calls=True)
  ref, entity = _register_entity_card(channel, working)
  title = "Working for 4s"

  async def scenario():
    await channel.tick_entity_clock(ref, title, preview="reasoning")
    entity.set_settings.assert_not_called()
    await channel.tick_entity_clock(ref, title, answer_summary="可以独立设置会话摘要。")
    await channel.tick_entity_clock(ref, "Working for 5s", answer_summary="可以独立设置会话摘要。")
    await channel.update_turn_card(ref, build_entity_working_card(
      summary="检查首页预览", current_tool="Read", has_tool_calls=True))

  asyncio.run(scenario())
  return channel, ref, entity


def test_working_summary_refreshes_in_place_and_done_replaces_it():
  channel, ref, entity = _tick_with_answer_summary()
  entity.set_settings.assert_called_once_with(
    {"config": {"summary": {"content": "可以独立设置会话摘要。"}}})
  entity.update_whole.assert_not_called()
  stored = channel._cardkit_entities[ref.message_id][1]
  assert stored["config"]["summary"]["content"] == "可以独立设置会话摘要。"
  assert stored["body"]["elements"][0]["header"] == timeline_header("Working for 5s")

  done = build_turn_card("done", body="首页现在显示最终答复。", elapsed=6, has_tool_calls=True)

  async def finish():
    assert await channel.update_turn_card(ref, done, force=True) == ref
    await channel.tick_entity_clock(ref, "Working for 7s", answer_summary="stale excerpt")

  asyncio.run(finish())
  entity.update_whole.assert_called_once_with(done)
  assert entity.set_settings.call_count == 1
  stored = channel._cardkit_entities[ref.message_id][1]
  assert stored["config"]["summary"]["content"] == "首页现在显示最终答复。"


def test_control_without_summary_patch_working_summary_stays_on_the_prompt(monkeypatch):
  monkeypatch.setattr(LarkChannel, "_patch_turn_summary", mock.AsyncMock())
  channel, ref, entity = _tick_with_answer_summary()
  entity.set_settings.assert_not_called()
  stored = channel._cardkit_entities[ref.message_id][1]
  assert stored["config"]["summary"]["content"] == "检查首页预览"


_CARDKIT_TIMEOUT = {"code": 2200, "msg": "Gateway timeout. Please try again later."}


def _clock_timeout_before_done(retry_response):
  ch = _entity_channel()
  ref = CardRef(message_id="om_e1", card_id="card_1", anchor="om_thread_root")
  replacement = CardRef(message_id="om_e2", card_id="card_2", anchor=ref.anchor)
  entity = CardEntity(TOKEN, ref.card_id)
  ch._register_cardkit_entity(ref.message_id, entity, _work_card())
  done = build_turn_card("done", body="final answer", elapsed=5)

  async def scenario():
    tick = await ch.tick_entity_clock(ref, "Thinking for 4s")
    return tick, await ch.update_turn_card(ref, done, force=True)

  with mock.patch.object(lark_api, "_request", side_effect=[
      _CARDKIT_TIMEOUT, retry_response, {"code": 0}]) as request, \
       mock.patch.object(ch, "_cardkit_recover", return_value=replacement) as recover:
    tick, result = asyncio.run(scenario())
  return ref, result, tick, entity, request.call_args_list, recover


@pytest.mark.parametrize("retry_response", [
    {"code": 0}, {"code": 200770, "msg": "recently consumed"}, _CARDKIT_TIMEOUT,
])
def test_clock_gateway_timeout_keeps_the_final_answer_on_the_original_card(
    retry_response):
  ref, result, tick, entity, calls, recover = _clock_timeout_before_done(retry_response)

  assert tick is True
  assert result == ref
  assert not entity.degraded
  recover.assert_not_called()
  first, retry, done = calls
  assert first == retry  # same PATCH, including its original sequence and UUID
  assert first.kwargs["method"] == "PATCH"
  assert done.kwargs["method"] == "PUT"
  assert done.args[0].endswith(f"/cards/{ref.card_id}")
  assert done.args[2]["sequence"] == first.args[2]["sequence"] + 1
  assert done.args[2]["uuid"] != first.args[2]["uuid"]


def test_control_unclassified_clock_gateway_timeout_replaces_the_card():
  with mock.patch.object(lark_api, "_cardkit_error",
                         new=lambda code, msg: lark_api.CardKitError(code, msg)):
    ref, result, tick, entity, calls, recover = _clock_timeout_before_done({"code": 0})

  assert tick is False
  assert result.message_id != ref.message_id
  assert entity.degraded
  assert len(calls) == 1
  recover.assert_awaited_once()
  assert recover.call_args.kwargs["stale_message_id"] == ref.message_id


def test_a_persistent_gateway_timeout_on_done_recovers_at_the_original_anchor():
  ch = _entity_channel()
  ref = CardRef(message_id="om_e1", card_id="card_1", anchor="om_thread_root")
  replacement = CardRef(message_id="om_e2", card_id="card_2", anchor=ref.anchor)
  ch._register_cardkit_entity(ref.message_id, CardEntity(TOKEN, ref.card_id), _work_card())
  done = build_turn_card("done", body="final answer", elapsed=5)
  with mock.patch.object(lark_api, "_request", return_value=_CARDKIT_TIMEOUT) as request, \
       mock.patch.object(ch, "_cardkit_recover", return_value=replacement) as recover:
    result = asyncio.run(ch.update_turn_card(ref, done, force=True))

  assert result == replacement
  first, retry = request.call_args_list
  assert first == retry
  recover.assert_awaited_once_with(
      done, "gateway timeout persisted", stale_message_id=ref.message_id,
      anchor=ref.anchor, retire_stale=True)


def test_the_clock_skips_a_title_it_already_painted():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)

  same = card["body"]["elements"][0]["header"]["title"]["content"]
  assert asyncio.run(ch.tick_entity_clock(ref, same)) is True

  entity.patch_element.assert_not_called()


def test_the_clock_never_repaints_a_final_card():
  """A finished card is SKIPPED, not a stop: a rollover freezes the old part
  with force=True in the MIDDLE of a turn, and the clock must move on to the
  next part instead of freezing there for the rest of the turn.

  The frozen part is working-SHAPED: it still carries an answer element, so
  the no-answer-element guard cannot be what saves it here — only the
  final-write marker can."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  frozen = _work_card(current_tool="Read")

  asyncio.run(ch.update_turn_card(ref, frozen, force=True))
  entity.patch_element.reset_mock()

  assert asyncio.run(
    ch.tick_entity_clock(ref, "Thinking for 9s")) is True
  entity.patch_element.assert_not_called()


def test_the_clock_skips_a_card_without_an_addressable_timeline():
  """An interrupt card (``build_turn_card("stopping")``) can travel as an
  entity without an addressable timeline. Patching a missing element is a business
  error, and an unclassified one DEGRADES a healthy entity — which replaces
  the card with a duplicate."""
  ch = _entity_channel()
  stopping = build_turn_card("stopping", elapsed=3)
  ref, entity = _register_entity_card(ch, stopping)
  entity.patch_element.reset_mock()

  assert asyncio.run(
    ch.tick_entity_clock(ref, "Thinking for 9s")) is False
  entity.patch_element.assert_not_called()


def test_control_without_the_timeline_guard_a_tick_patches_a_missing_element():
  """Permanent control: with the timeline lookup patched to 'found', the same
  tick goes straight at the missing element — the degrade path."""
  ch = _entity_channel()
  stopping = build_turn_card("stopping", elapsed=3)
  ref, entity = _register_entity_card(ch, stopping)
  entity.patch_element.reset_mock()

  with mock.patch("nemo.lark_channel._entity_element", return_value={}):
    assert asyncio.run(
      ch.tick_entity_clock(ref, "Thinking for 9s")) is True
  entity.patch_element.assert_called_once_with(
    TIMELINE_ELEMENT_ID, {"header": timeline_header("Thinking for 9s")},
    source="elapsed-clock")


def test_the_clock_ignores_a_legacy_card():
  """A legacy ref has no element transport: the ⏱ lives in its header."""
  ch = _entity_channel()
  assert asyncio.run(ch.tick_entity_clock(
    CardRef(message_id="om_legacy"), "Thinking for 9s")) is False


def test_control_without_the_finished_marker_a_late_tick_repaints_the_card():
  """Permanent control: drop the final-write marker and the same late tick
  lands on the frozen part — the exact resurrection the marker prevents.

  A Done card would prove nothing: it has no answer element, so the
  no-answer-element guard stops that tick all by itself. A frozen ROLLOVER
  part (working-shaped, answer element intact) is the case ONLY the marker
  covers."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  frozen = _work_card(current_tool="Read")
  # Patch the marker out of the FINAL WRITE (that is where the fix lives);
  # patching it off the tick would prove nothing.
  with mock.patch.object(ch, "_mark_entity_finished"):
    asyncio.run(ch.update_turn_card(ref, frozen, force=True))
  entity.patch_element.reset_mock()

  ok = asyncio.run(
    ch.tick_entity_clock(ref, "Thinking for 9s"))

  assert ok is True
  entity.patch_element.assert_called_once()


def test_send_turn_card_in_thread_returns_an_entity_ref_and_thread_id():
  """A fork's working card is an ENTITY card sent as a threaded reply.

  Both halves must hold together: the entity is created and registered like
  a main-turn card (so every later update diff can address its elements),
  and the send is a threaded reply (so the branch's cards stay in its
  sub-thread). The thread id Lark returns is the fork's routing key.
  """
  ch = _entity_channel()
  card = _work_card()
  entity = mock.Mock()
  entity.card_id = "card_1"
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity_in_thread",
                  return_value=("om_e1", "omt_9")) as send:
    ref, thread_id = asyncio.run(
      ch.send_turn_card_in_thread("om_anchor", card))

  # The ref carries the branch anchor: a later replacement (degradation)
  # must be re-posted INTO the thread, not at the chat root.
  assert ref == CardRef(
    message_id="om_e1", card_id="card_1", anchor="om_anchor")
  assert thread_id == "omt_9"
  assert send.call_args[0][1] == "om_anchor"
  assert ch._cardkit_entities["om_e1"] == (entity, card)


def test_a_topic_chat_sends_the_entity_as_a_threaded_reply():
  """Topic chats route every card as a reply to the user's message.

  The entity send must do the same or the card lands outside the topic —
  which is why removing the topic→legacy gate meant routing the entity
  through the SAME threaded call a /fork branch uses (verified live
  2026-12-13), not merely deleting the gate.
  """
  ch = _entity_channel(chat_mode="topic")
  ch._reply_anchor = "om_user"
  entity = mock.Mock()
  entity.card_id = "card_1"
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity_in_thread",
                  return_value=("om_e1", "omt_9")) as send:
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  # A topic chat's card is threaded, so its ref carries the same anchor —
  # a replacement must stay inside the topic.
  assert ref == CardRef(
    message_id="om_e1", card_id="card_1", anchor="om_user")
  assert send.call_args[0][1] == "om_user"


def test_send_turn_card_raises_instead_of_posting_a_legacy_card():
  """A business failure is definitive: there is one card transport, so the
  call raises and the turn runs cardless (Done then sends the answer as
  text). It must never quietly become a second card kind."""
  ch = _entity_channel()
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  side_effect=RuntimeError("card rejected")), \
       mock.patch("nemo.lark_channel.lark_api.send_card") as legacy, \
       mock.patch("nemo.lark_channel.lark_api.reply_card") as legacy_reply:
    with pytest.raises(RuntimeError, match="card rejected"):
      asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  legacy.assert_not_called()
  legacy_reply.assert_not_called()
  assert ch._cardkit_entities == {}


def test_send_turn_card_retries_a_transient_failure_before_giving_up():
  """The first card of a turn is the one write no later event can make up
  for, and an edge/WAF 403 is transient — so it gets a bounded retry instead
  of costing the turn its card."""
  ch = _entity_channel()
  entity = mock.Mock()
  entity.card_id = "card_1"
  edge = _make_edge_403()
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  side_effect=[edge, entity]), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity",
                  return_value="om_e1"):
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  assert ref == CardRef(message_id="om_e1", card_id="card_1")


def test_control_without_the_retry_a_single_edge_blip_loses_the_card():
  """Permanent control: with no retry budget the same single blip raises,
  and the turn runs cardless — the regression the retry prevents."""
  ch = _entity_channel()
  edge = _make_edge_403()
  with mock.patch("nemo.lark_channel.EDGE_403_BACKOFF", ()), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  side_effect=edge):
    with pytest.raises(urllib.error.HTTPError):
      asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))


def test_a_ref_without_a_card_entity_is_replaced_with_a_fresh_card():
  """Persisted state written by an older build may carry a message id and
  no card_id. That message's entity state is unknown, so it is never
  PATCHed — a fresh entity card replaces it."""
  ch = _entity_channel()
  ref = CardRef(message_id="om_plain")
  entity = mock.Mock()
  entity.card_id = "card_2"
  p1, p2, p3 = _card_patches(send_return="om_e2")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, _work_card()))

  assert result == CardRef(message_id="om_e2", card_id="card_2")
  legacy_patch.assert_not_called()


def test_update_turn_card_patches_only_the_status_element():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  incoming = _work_card(current_tool="Read")
  with _cardkit_ok():
    result = asyncio.run(ch.update_turn_card(ref, incoming))
  assert result == ref
  entity.patch_element.assert_called_once()
  element_id, payload = entity.patch_element.call_args[0]
  assert element_id == "status"
  assert payload["content"] == "`Read`"
  entity.add_elements.assert_not_called()
  entity.update_whole.assert_not_called()
  assert ch._cardkit_entities["om_e1"][1] == incoming


def test_a_compact_notice_refresh_patches_the_compact_element_only():
  """A mid-turn compaction notice change costs ONE content PATCH of the
  ``compact`` element (which renders after the Thinking panel) — never a
  whole PUT, which would collapse an open Thinking panel."""
  ch = _entity_channel()
  card = _work_card(steps=[ThinkingStep("tool", "ls")])
  ref, entity = _register_entity_card(ch, card)
  entity.reset_mock()
  incoming = _work_card(
    steps=[ThinkingStep("tool", "ls")],
    compact_notice="🗜 上下文自动压缩中…",
  )
  with _cardkit_ok():
    result = asyncio.run(ch.update_turn_card(ref, incoming))
  assert result == ref
  entity.update_whole.assert_not_called()
  entity.add_elements.assert_not_called()
  entity.patch_element.assert_called_once()
  element_id, payload = entity.patch_element.call_args[0]
  assert element_id == "compact"
  assert payload["content"] == (
    "<font color='grey'>🗜 上下文自动压缩中…</font>")


def test_a_step_arriving_mid_stream_never_rebuilds_the_card():
  """THE anti-overwrite property of the native Thinking panel.

  A collapsible_panel's open state is client-local and is reset only when
  Lark rebuilds the card (a whole PUT). A step that arrives while the
  answer streams must therefore cost ONE append into the panel — never a
  PUT. Measured live 2026-12-12 on two diagnostic cards: element PATCHes
  and appends left every tapped panel open.
  """
  ch = _entity_channel()
  s0 = ThinkingStep(kind="thinking", content="first")
  ref, entity = _register_entity_card(ch, _work_card(steps=[s0]))
  s1 = ThinkingStep(kind="tool", content="Read file.py")
  with _cardkit_ok():
    asyncio.run(ch.update_turn_card(ref, _work_card(steps=[s0, s1])))
  entity.update_whole.assert_not_called()
  entity.add_elements.assert_called_once()
  assert entity.add_elements.call_args[1]["target"] == "timeline"


def test_the_elapsed_timer_never_costs_a_whole_put():
  """The timeline title ticks by an element patch."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.reset_mock()

  assert asyncio.run(ch.tick_entity_clock(
    ref, "Thinking for 1m 35s")) is True
  entity.update_whole.assert_not_called()
  entity.patch_element.assert_called_once()
  element_id, payload = entity.patch_element.call_args[0]
  assert element_id == TIMELINE_ELEMENT_ID
  assert payload["header"] == timeline_header("Thinking for 1m 35s")


def test_control_an_escalating_title_would_rebuild_the_card():
  """Permanent control for test_the_elapsed_timer_never_costs_a_whole_put:
  with the elapsed value in the header (the pre-fix builder), the same tick
  becomes a whole-card PUT — the reset this design exists to avoid."""
  real = build_entity_working_card

  def _title_card(elapsed):
    card = real(steps=[], current_tool="", status_notice="")
    card["header"] = {
      "title": {"tag": "plain_text", "content": _elapsed_title(elapsed)},
      "template": "grey",
    }
    return card

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _title_card(5))
  with _cardkit_ok():
    asyncio.run(ch.update_turn_card(ref, _title_card(95)))
  entity.update_whole.assert_called_once()
  entity.patch_element.assert_not_called()


def test_update_turn_card_with_no_change_costs_no_request():
  ch = _entity_channel()
  card = _work_card(current_tool="Read")
  ref, entity = _register_entity_card(ch, card)
  with _cardkit_ok():
    asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Read")))
  entity.patch_element.assert_not_called()
  entity.add_elements.assert_not_called()
  entity.update_whole.assert_not_called()


def test_update_turn_card_puts_the_whole_card_on_a_structural_change():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  incoming = build_entity_working_card(
    pending_question=PendingQuestion(
      questions=[{"header": "Size", "question": "Pick a size",
                  "options": [{"label": "S"}, {"label": "M"}]}],
      nonce="n1"),
    chat_id=ch.chat_id)
  with _cardkit_ok():
    asyncio.run(ch.update_turn_card(ref, incoming))
  entity.update_whole.assert_called_once_with(incoming)
  entity.patch_element.assert_not_called()
  entity.add_elements.assert_not_called()


def _done_card_with_media():
  return build_turn_card("done", body=(
    "完整正文\n\n![截图](img_v3_invalid)\n\n"
    "```fold 数据\n```chart\n"
    '{"type":"bar","data":{"values":[{"d":"Mon","n":3}]},'
    '"xField":"d","yField":"n"}\n```\n```'))


@pytest.mark.parametrize("code", [200550, 200570])
def test_rejected_media_retries_with_text_on_the_same_entity(code):
  ch = _entity_channel()
  ref = CardRef(message_id="om_e1", card_id="card_1")
  entity = CardEntity(TOKEN, ref.card_id)
  ch._register_cardkit_entity(ref.message_id, entity, _work_card())
  card = _done_card_with_media()
  rejection = lark_api._cardkit_error(code, "invalid chart or image")
  with mock.patch.object(lark_api, "cardkit_update_card",
                         side_effect=[rejection, None]) as put, \
       mock.patch.object(ch, "_cardkit_recover") as replace:
    result = asyncio.run(ch.update_turn_card(ref, card, force=True))

  assert result == ref
  assert not entity.degraded
  replace.assert_not_called()
  first, second = put.call_args_list
  assert first.args[2] == card
  assert second.kwargs["sequence"] == first.kwargs["sequence"] + 1
  assert second.kwargs["uuid"] != first.kwargs["uuid"]
  rendered = second.args[2]
  assert ch._cardkit_entities[ref.message_id] == (entity, rendered)
  elements = rendered["body"]["elements"]
  assert elements[1]["content"] == "完整正文\n\n截图（图片未嵌入）"
  assert elements[2]["tag"] == "collapsible_panel"
  chart_text = elements[2]["elements"][0]["content"]
  assert json.loads(chart_text.splitlines()[1])["data"]["values"] == [
    {"d": "Mon", "n": 3}]


def test_control_without_media_fallback_the_done_card_is_rejected():
  ch = _entity_channel()
  ref = CardRef(message_id="om_e1", card_id="card_1")
  entity = CardEntity(TOKEN, ref.card_id)
  ch._register_cardkit_entity(ref.message_id, entity, _work_card())
  card = _done_card_with_media()
  rejection = lark_api._cardkit_error(200550, "chart spec is invalid")
  with mock.patch.object(lark_api, "cardkit_update_card",
                         side_effect=rejection) as put, \
       mock.patch("nemo.lark_channel.card_with_media_as_text", return_value=card), \
       pytest.raises(lark_api.CardKitContentError):
    asyncio.run(ch.update_turn_card(ref, card, force=True))

  put.assert_called_once()


def test_a_rejected_entity_create_sends_one_card_with_a_matching_snapshot():
  ch = _entity_channel()
  entity = CardEntity(TOKEN, "card_1")
  rejection = lark_api._cardkit_error(200570, "invalid image key")
  card = _done_card_with_media()
  p1, p2, p3 = _card_patches()
  with p1, p2, p3 as send, \
       mock.patch.object(CardEntity, "create", side_effect=[rejection, entity]) as create:
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, card))

  send.assert_called_once()
  assert create.call_args_list[0].args[1] == card
  rendered = create.call_args_list[1].args[1]
  assert rendered != card
  assert ch._cardkit_entities[ref.message_id] == (entity, rendered)


def test_update_turn_card_unknown_entity_replaces_instead_of_patching():
  """An entity message this process has no writer for must NEVER be routed
  to the legacy PATCH (G1) — it is replaced by a fresh entity card."""
  ch = _entity_channel()
  ref = CardRef(message_id="om_unknown", card_id="card_gone")
  card = _work_card()
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, card))

  legacy_patch.assert_not_called()
  assert result == CardRef(message_id="om_new", card_id="card_new")
  assert ch._cardkit_entities["om_new"] == (new_entity, card)


def test_update_turn_card_degraded_entity_replaces_the_card():
  """A degraded entity is never CardKit-written again — and its message is
  retired into a pointer note.

  The old entity takes no more ops, so its last render ("Working… ⏱ 20m 41s"
  in the 2026-12-13 report) would sit above the replacement for ever. The
  MESSAGE can still be legacy-PATCHed: on an entity this process has
  abandoned, losing its element structure is the goal.
  """
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  incoming = _work_card(current_tool="Bash")
  entity.patch_element.side_effect = CardKitDegradedError("sequence conflict")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, incoming))

  # CardKit never touches the dead entity; the only write is the note.
  entity.patch_element.assert_called_once()
  entity.update_whole.assert_not_called()
  entity.append_elements.assert_not_called()
  legacy_patch.assert_called_once()
  retired_id, retired_card = legacy_patch.call_args[0][1:3]
  assert retired_id == "om_e1"
  assert "已失效" in retired_card["body"]["elements"][0]["content"]
  assert result == CardRef(message_id="om_new", card_id="card_new")


def test_a_failed_replacement_does_not_retire_the_old_card():
  """A "final result below" note is only honest once the replacement exists.

  Regression (2026-12-22, oc_1869659d…): an oversized /fork working card
  degraded on 300315 (element limit). The recovery card was built from the
  SAME oversized render, so creating it failed — but the old message had
  already been retired into the pointer note, leaving the chat with "see
  the new card below" and no card below for five minutes. The stale message
  must keep its last render until the replacement is actually posted.
  """
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = CardKitDegradedError("element limit")
  tok, inval = _card_patches()[:2]
  with tok, inval, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  side_effect=lark_api.CardKitError(
                    300305, "element exceeds the limit")), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    with pytest.raises(lark_api.CardKitError):
      asyncio.run(ch.update_turn_card(
        ref, _work_card(current_tool="Bash")))
  legacy_patch.assert_not_called()
  # The dead entity is still dropped as a writer.
  assert ref.message_id not in ch._cardkit_entities


def test_control_retiring_before_posting_leaves_only_the_dead_pointer():
  """Permanent control: restore the old retire-first order under the same
  failed replacement and the stale message is patched into the pointer note
  with nothing below it — the regression the ordering fix prevents."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = CardKitDegradedError("element limit")

  async def _legacy_recover(self, card, reason, *, stale_message_id="",
                            anchor="", retire_stale=False):
    if stale_message_id:
      self._cardkit_entities.pop(stale_message_id, None)
      self._live_answers.pop(stale_message_id, None)
      self._mark_entity_finished(stale_message_id)
      if retire_stale:
        await self._retire_stale_card(stale_message_id, reason)
    raise lark_api.CardKitError(300305, "element exceeds the limit")

  tok, inval = _card_patches()[:2]
  with tok, inval, \
       mock.patch.object(LarkChannel, "_cardkit_recover", new=_legacy_recover), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    with pytest.raises(lark_api.CardKitError):
      asyncio.run(ch.update_turn_card(
        ref, _work_card(current_tool="Bash")))
  legacy_patch.assert_called_once()
  retired_id, retired_card = legacy_patch.call_args[0][1:3]
  assert retired_id == ref.message_id
  assert "已失效" in retired_card["body"]["elements"][0]["content"]


def test_an_entity_unknown_to_this_process_is_replaced_without_retiring():
  """A restart (or a duplicate daemon) can leave an entity card this
  process holds no writer for. It may be LIVE and owned by the other
  daemon, so the replacement must not legacy-PATCH it.
  """
  ch = _entity_channel()
  ref = CardRef(message_id="om_orphan", card_id="card_orphan")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, _work_card()))

  legacy_patch.assert_not_called()
  assert result == CardRef(message_id="om_new", card_id="card_new")


def test_control_without_retirement_the_chat_keeps_a_frozen_working_card():
  """Permanent control: drop the retirement and the abandoned message keeps
  its last working render — the exact orphan the user reported."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = CardKitDegradedError("sequence conflict")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch.object(LarkChannel, "_retire_stale_card",
                         new=_async_noop), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Bash")))

  legacy_patch.assert_not_called()


def test_a_degraded_branch_card_is_replaced_inside_its_thread():
  """A /fork card that degrades must be re-posted INTO the branch thread.

  The replacement is a brand-new entity, so it is sent, not PATCHed — and
  the only thing that says WHERE is the ref's anchor. Without it a degraded
  branch card (or any degradation after a restart) surfaced at the chat
  root, silently pulling the branch's card out of its thread.
  """
  ch = _entity_channel()
  card = _work_card()
  entity = mock.Mock()
  entity.card_id = "card_1"
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity_in_thread",
                  return_value=("om_e1", "omt_1")):
    ref, _ = asyncio.run(ch.send_turn_card_in_thread("om_root", card))

  entity.patch_element.side_effect = CardKitDegradedError("sequence conflict")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  q1, q2, _ = _card_patches()
  with q1, q2, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity_in_thread",
                  return_value=("om_new", "omt_1")) as threaded, \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity") as plain:
    result = asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Bash")))

  plain.assert_not_called()
  assert threaded.call_args[0][1] == "om_root"
  assert result == CardRef(
    message_id="om_new", card_id="card_new", anchor="om_root")


def test_an_entity_send_creates_the_entity_once_across_retries():
  """A retried send reuses its card_id — a retry must not double the card.

  The create half is side-effect free (an unreferenced entity is invisible),
  so it runs ONCE; only the send is retried. This removes one of the two
  ways a retry could leave the chat with two working cards.
  """
  ch = _entity_channel()
  entity = mock.Mock()
  entity.card_id = "card_1"
  create = mock.Mock(return_value=entity)
  flaky = mock.Mock(side_effect=[_make_edge_403(), "om_e1"])
  p1, p2, _ = _card_patches()
  with p1, p2, \
       mock.patch("nemo.lark_channel.CardEntity.create", create), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity", flaky), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  assert create.call_count == 1
  assert flaky.call_count == 2
  assert ref.message_id == "om_e1"


def test_a_stale_token_on_create_is_refreshed_and_retried():
  """The create rides the auth-retry path, like every other Lark call.

  Lark reports an expired tenant token as a business code (99991663/99991668
  in a JSON body), so it is a CardKitError, not an OSError. Treating it as a
  plain business failure would abandon a healthy turn's card over a
  credential blip the very next ``get_token`` fixes.
  """
  from nemo.lark.api import CardKitAuthError

  ch = _entity_channel()
  entity = mock.Mock()
  entity.card_id = "card_1"
  create = mock.Mock(side_effect=[CardKitAuthError(99991663, "expired"),
                                  entity])
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.CardEntity.create", create), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate:
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  invalidate.assert_called_once()
  assert create.call_count == 2
  assert ref.card_id == "card_1"


def test_update_turn_card_edge_403_drops_a_progress_refresh():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  incoming = _work_card(current_tool="Read")
  entity.patch_element.side_effect = _make_edge_403()
  with _cardkit_ok(), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    result = asyncio.run(ch.update_turn_card(ref, incoming))
    calls = entity.patch_element.call_count
    # Parked: a second refresh inside the cooldown makes no HTTP call at all.
    asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Bash")))
  assert result == ref
  assert calls > 0
  assert entity.patch_element.call_count == calls
  assert ch._edge_park[1] == "om_e1"


def test_update_turn_card_edge_403_force_replaces_a_final_card():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  entity.patch_element.side_effect = _make_edge_403()
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch, \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    result = asyncio.run(
      ch.update_turn_card(ref, _work_card(current_tool="Read"), force=True))
  assert result == CardRef(message_id="om_new", card_id="card_new")
  # The edge-blocked card is retired, not left frozen above the Done card.
  assert legacy_patch.call_args[0][1] == "om_e1"


def test_a_final_write_that_fails_replaces_the_card_inside_its_thread():
  """The force=True recovery carries the ref's anchor, like every other one.

  A /fork branch's Done card (or a topic chat's final card) that hits a
  persistent edge 403 is re-posted — and it must be re-posted INTO its
  thread. This call site used to omit ``anchor=ref.anchor``, so only the
  FINAL write failure (the one that matters most) escaped the branch and
  landed at the chat root.
  """
  ch = _entity_channel()
  card = _work_card()
  entity = mock.Mock()
  entity.card_id = "card_1"
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity_in_thread",
                  return_value=("om_e1", "omt_1")):
    ref, _ = asyncio.run(ch.send_turn_card_in_thread("om_root", card))

  entity.patch_element.side_effect = _make_edge_403()
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  q1, q2, _ = _card_patches()
  with q1, q2, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity_in_thread",
                  return_value=("om_new", "omt_1")) as threaded, \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity") as plain, \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    result = asyncio.run(
      ch.update_turn_card(ref, _work_card(current_tool="Read"), force=True))

  plain.assert_not_called()
  assert threaded.call_args[0][1] == "om_root"
  assert result == CardRef(
    message_id="om_new", card_id="card_new", anchor="om_root")


def test_a_rate_limited_entity_send_is_retried():
  """Lark answers "slow down" as HTTP 200 + a JSON code, not an HTTP 429.

  ``_request`` returns the dict, so the send raised a plain RuntimeError
  before (not an OSError) and the classifier called it permanent — one
  rate-limited send cost the turn its only card. The typed
  CardKitRateLimitError is the signal, and such a send wrote nothing.
  """
  from nemo.lark.api import CardKitRateLimitError

  ch = _entity_channel()
  entity = mock.Mock()
  entity.card_id = "card_1"
  flaky = mock.Mock(side_effect=[
    CardKitRateLimitError(230020, "too frequent"), "om_e1"])
  p1, p2, _ = _card_patches()
  with p1, p2, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity), \
       mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity", flaky), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  assert flaky.call_count == 2
  assert ref.message_id == "om_e1"


def test_a_transient_create_failure_is_retried():
  """A network blip on CREATE used to abandon the turn's only card.

  The create is as retriable as the send: when it fails, no entity exists,
  so retrying it cannot double the card.
  """
  ch = _entity_channel()
  entity = mock.Mock()
  entity.card_id = "card_1"
  create = mock.Mock(side_effect=[ConnectionError("reset"), entity])
  p1, p2, p3 = _card_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create", create), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, _work_card()))

  assert create.call_count == 2
  assert ref.card_id == "card_1"


def test_update_turn_card_genuine_403_replaces_the_card():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = _make_edge_403(request_id="req-real")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Read")))
  assert result == CardRef(message_id="om_new", card_id="card_new")
  assert legacy_patch.call_args[0][1] == "om_e1"


def test_update_turn_card_auth_401_refreshes_the_entity_token_and_retries():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = [
    urllib.error.HTTPError("u", 401, "Unauthorized", None, None),
    None,
  ]
  with _cardkit_ok(), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate:
    result = asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Read")))
  assert result == ref
  invalidate.assert_called_once()
  entity.refresh_token.assert_called_once_with("t")
  assert entity.patch_element.call_count == 2


# --- permanent controls ----------------------------------------------------
#
# Each control runs the PRE-FIX behaviour through the same assertions, so the
# tests above are proven to discriminate rather than merely pass.

def test_control_entity_update_routed_to_the_legacy_patch_hits_the_message():
  """Without the entity transport, an entity ref falls through to the legacy
  PATCH of the entity message — exactly the destructive write (G1) the real
  tests assert does not happen."""
  ch = _entity_channel()

  async def _pre_fix(self, ref, card, *, force=False):
    return await LarkChannel.update_card(self, ref.message_id, card)

  ref = CardRef(message_id="om_entity", card_id="card_1")
  with mock.patch.object(LarkChannel, "update_turn_card", _pre_fix), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.lark_api.update_card",
                  return_value="om_entity") as legacy_patch:
    asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Read")))

  legacy_patch.assert_called_once()
  assert legacy_patch.call_args[0][1] == "om_entity"


def test_a_forgotten_get_token_patch_fails_instead_of_reaching_lark():
  """The hermetic-network guard (tests/conftest.py) in action.

  These tests exercise the token-RETRY path, and a missing ``get_token``
  patch once escaped the suite to Lark's real token endpoint (symptom: a
  confusing ``RuntimeError: Token error: {'code': 10003 ...}``). The guard
  turns that into a self-explanatory failure before any HTTP happens."""
  from nemo.lark import auth

  auth.invalidate()
  with pytest.raises(AssertionError, match="real network call"):
    auth.get_token("cli_not_real", "secret")


def test_control_a_done_card_updated_as_progress_is_dropped_on_edge_403():
  """Control for the force contract: the SAME final card, updated through the
  disposable progress path (force=False), is dropped during an edge block —
  the user never sees the answer. This is why the agent must pass force=True
  for Done/Error/Stopped; the real tests assert it does."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  done = build_turn_card("done", body="**answer**", elapsed=3,
                         chat_id=ch.chat_id)
  entity.update_whole.side_effect = _make_edge_403()
  with _cardkit_ok(), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.CardEntity.create") as create:
    result = asyncio.run(ch.update_turn_card(ref, done, force=False))

  # Dropped: same handle, no replacement card posted.
  assert result == ref
  create.assert_not_called()


# ---------------------------------------------------------------------------
# Stage C — live answer reveal (CARDKIT_PLAN.md)
# ---------------------------------------------------------------------------
#
# The answer element exists on every entity working card (blank " " until
# answered). With a real token stream the channel grows it as text ACTUALLY
# arrives (``live_turn_answer``), coalescing to Lark's 10-updates/s per-card
# cap. There is no pacing: a turn without deltas lands the whole answer in one
# patch, and the Done PUT never waits on anything. ``streaming_mode`` is never
# opened at all — transitioning out of it repainted the whole card white for
# one frame in dark mode (measured 2026-12-12).


def _answer_element(card: dict) -> dict:
  for el in card["body"]["elements"]:
    if el.get("element_id") == "answer":
      return el
  raise AssertionError("entity working card has no answer element")


def _stage_c_patches():
  return (
    mock.patch("nemo.lark_channel.preflight.cardkit_stream_enabled",
               return_value=True),
    mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"),
    mock.patch("nemo.lark_channel.lark_auth.invalidate"),
  )


def _patch_contents(entity) -> list[str]:
  return [c.args[1]["content"] for c in entity.method_calls
          if c[0] == "patch_element" and c.args[0] == "answer"]


def test_entity_working_card_has_a_blank_answer_element():
  card = _work_card(current_tool="Read")
  assert _answer_element(card)["content"] == " "


def test_stream_turn_answer_writes_the_answer_in_one_patch():
  """No token stream → the answer arrived complete → it is shown complete.

  No streaming_mode (entering/leaving it is what flashed the card) and no
  sleeps: holding the Done card back would only make the user wait for
  nothing after the answer was already produced.
  """
  async def _forbidden_sleep(seconds: float) -> None:
    raise AssertionError(f"answer reveal must never sleep (got {seconds})")

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep",
                              new=_forbidden_sleep):
    out = asyncio.run(ch.stream_turn_answer(ref, "final answer"))

  assert out is ref
  assert entity.set_settings.call_count == 0
  assert entity.update_content.call_count == 0
  entity.patch_element.assert_called_once_with(
    "answer", {"content": "final answer"}, source="final-answer")
  # The local snapshot is no longer allowed to believe the answer is blank.
  assert _answer_element(
    ch._cardkit_entities["om_e1"][1])["content"] == "final answer"
  assert ch._live_answers == {}


def test_control_a_paced_reveal_would_be_observable_as_a_sleep():
  """Permanent control: pacing shows up as a sleep, and the real path must
  take none. A future "make it smoother" change cannot sneak the old
  artificial delay back in without this failing."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  sleeps: list[float] = []

  async def record(seconds: float) -> None:
    sleeps.append(seconds)

  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep", new=record):
    asyncio.run(ch.stream_turn_answer(ref, "answer"))
  assert sleeps == []


def test_live_turn_answer_grows_the_element_as_text_arrives():
  """Each update carries the accumulated text that has ACTUALLY arrived; the
  throttle only skips intermediate frames — the next one carries them."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  clock = {"t": 1000.0}
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, mock.patch(
      "nemo.lark_channel.time.monotonic", side_effect=lambda: clock["t"]):
    async def scenario() -> None:
      await ch.live_turn_answer(ref, "Hel")
      state = ch._live_answers[ref.message_id]
      assert state.task is not None
      await state.task
      # Inside the coalescing window: text accumulates, no extra PATCH.
      await ch.live_turn_answer(ref, "Hello")
      assert _patch_contents(entity) == ["Hel"]
      clock["t"] += 0.2
      await ch.live_turn_answer(ref, "Hello world")
      await ch._live_answers[ref.message_id].task
    asyncio.run(scenario())

  assert _patch_contents(entity) == ["Hel", "Hello world"]


def test_live_turn_answer_backs_off_after_a_rate_limit():
  from nemo.lark.api import CardKitRateLimitError

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = CardKitRateLimitError(230020, "slow down")
  clock = {"t": 1000.0}
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, mock.patch(
      "nemo.lark_channel.time.monotonic", side_effect=lambda: clock["t"]):
    async def scenario() -> None:
      await ch.live_turn_answer(ref, "one")
      await ch._live_answers[ref.message_id].task  # rate limited, no raise
      clock["t"] += 0.5
      await ch.live_turn_answer(ref, "one two")    # still backing off
    asyncio.run(scenario())
  assert entity.patch_element.call_count == 1


def test_live_turn_answer_failure_stops_the_feed_without_raising():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = RuntimeError("boom")
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3:
    async def scenario() -> None:
      await ch.live_turn_answer(ref, "one")
      await ch._live_answers[ref.message_id].task
      await ch.live_turn_answer(ref, "one two")  # failed state: a no-op
    asyncio.run(scenario())
  assert entity.patch_element.call_count == 1


def test_stream_turn_answer_drains_a_pending_live_patch_first():
  """The final write must be the LAST word: a live PATCH still in flight is
  awaited first, so a stale prefix can never land after the full text."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3:
    async def scenario() -> None:
      await ch.live_turn_answer(ref, "partial")
      await ch.stream_turn_answer(ref, "partial and the rest")
    asyncio.run(scenario())
  assert _patch_contents(entity)[-1] == "partial and the rest"
  assert ch._live_answers == {}


def test_stop_turn_answer_stream_waits_out_the_write():
  """Stopping the reveal must NOT cancel a PATCH in flight.

  The op's sequence is already allocated and the worker runs in a thread that
  a cancelled task cannot stop — cancelling would release the entity write
  lock while the write is still travelling, and the next writer could be
  reordered ahead of it (300317 → a healthy card degraded and replaced).
  """
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_c_patches()
  # NOTE: never freeze nemo.lark_channel.time.monotonic here — the event
  # loop's own clock is the same module attribute, so `asyncio.sleep` below
  # stops expiring and the test hangs instead of failing. The pacing floor
  # is irrelevant to this test: ``state.last_patch`` starts at 0.0, so the
  # real monotonic value clears it immediately.
  with p1, p2, p3:
    async def scenario() -> None:
      released = asyncio.Event()

      async def _in_flight_worker(state) -> None:
        await released.wait()

      with mock.patch.object(ch, "_flush_live_answer", new=_in_flight_worker):
        await ch.live_turn_answer(ref, "typing")
        state = ch._live_answers[ref.message_id]
        assert state.task is not None and not state.task.done()
        # The stop waits for the write instead of killing it.
        stopper = asyncio.create_task(ch.stop_turn_answer_stream(ref))
        await asyncio.sleep(0.01)
        assert not stopper.done()
        released.set()
        await stopper
        assert state.task.done() and not state.task.cancelled()
    asyncio.run(scenario())
  assert entity.method_calls == []  # no platform stream to close
  assert ch._live_answers == {}


def test_control_cancelling_mid_write_releases_the_lock_early():
  """Permanent control: cancel a worker that holds the entity lock and a
  second writer walks straight in while the "thread" is still writing — the
  ordering violation the await prevents."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entered = asyncio.Event()

  async def scenario() -> None:
    async def _holder() -> None:
      async with ch._entity_write_lock(ref.message_id):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(_holder())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    # The cancelled holder is gone — yet its write would still be in flight.
    assert not ch._entity_write_lock(ref.message_id).locked()

  asyncio.run(scenario())


def test_live_turn_answer_honours_the_stage_c_kill_switch():
  """NEMO_CARDKIT_STREAM=0 must silence BOTH halves of the reveal — the live
  per-delta PATCH and the final pre-write — or the switch does nothing."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_c_patches()
  gated = mock.patch("nemo.lark_channel.preflight.cardkit_stream_enabled",
                     return_value=False)
  with p1, p2, p3, gated, mock.patch(
      "nemo.lark_channel.time.monotonic", return_value=1000.0):
    asyncio.run(ch.live_turn_answer(ref, "typing"))
  assert ch._live_answers == {}
  entity.patch_element.assert_not_called()


def test_stop_turn_answer_stream_is_a_noop_without_a_live_answer():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  asyncio.run(ch.stop_turn_answer_stream(ref))
  assert entity.method_calls == []


def test_a_working_card_refresh_keeps_the_live_answer_visible():
  """A structural refresh (here: an answered question appears) re-renders the
  whole card with a BLANK answer element; the live text must survive it (it
  is injected into both diff sides), or the user watches the answer disappear
  mid-generation and come back at Done."""
  from nemo.channel import AnsweredQuestion

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  incoming = build_entity_working_card(answered_questions=[
    AnsweredQuestion(header="Q", question="pick one", answer="A")])
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.time.monotonic",
                              return_value=1000.0):
    async def scenario() -> None:
      await ch.live_turn_answer(ref, "half an ans")
      await ch._live_answers[ref.message_id].task
      await ch.update_turn_card(ref, incoming)
    asyncio.run(scenario())
  assert entity.update_whole.call_count == 1
  put = entity.update_whole.call_args.args[0]
  assert _answer_element(put)["content"] == "half an ans"


def test_control_without_injection_a_refresh_wipes_the_answer():
  """Permanent control: with the injection disabled, the SAME whole PUT
  carries the blank placeholder — the wipe this pins."""
  from nemo.channel import AnsweredQuestion

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  incoming = build_entity_working_card(answered_questions=[
    AnsweredQuestion(header="Q", question="pick one", answer="A")])
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.time.monotonic",
                              return_value=1000.0), \
       mock.patch("nemo.lark_channel._entity_set_answer",
                  side_effect=lambda card, content: False):
    async def scenario() -> None:
      await ch.live_turn_answer(ref, "half an ans")
      await ch._live_answers[ref.message_id].task
      await ch.update_turn_card(ref, incoming)
    asyncio.run(scenario())
  assert entity.update_whole.call_count == 1
  wiped = entity.update_whole.call_args.args[0]
  assert _answer_element(wiped)["content"] == " "


def test_a_card_update_waits_for_the_live_patch_in_flight():
  """ONE writer per entity: CardKit's ``sequence`` must arrive strictly
  increasing (300317 otherwise) and the conflict REPLACES the card. The live
  answer runs in a worker thread, so a progress refresh must wait for it
  instead of carrying a newer sequence past it."""
  from nemo.channel import AnsweredQuestion

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  order: list[str] = []
  gate = asyncio.Event()

  async def worker(state):
    await gate.wait()
    order.append("live")

  def whole(_card):
    order.append("whole")

  entity.update_whole.side_effect = whole
  incoming = build_entity_working_card(answered_questions=[
    AnsweredQuestion(header="Q", question="pick one", answer="A")])
  p1, p2, p3 = _stage_c_patches()
  # NOTE: never freeze nemo.lark_channel.time.monotonic here — the event
  # loop's own clock is the same module attribute, so asyncio.sleep stops
  # expiring and the test hangs instead of failing.
  with p1, p2, p3:
    async def scenario() -> None:
      with mock.patch.object(ch, "_flush_live_answer", new=worker):
        await ch.live_turn_answer(ref, "typing")
        update = asyncio.create_task(ch.update_turn_card(ref, incoming))
        await asyncio.sleep(0.05)
        assert not update.done(), "the refresh overtook the live PATCH"
        gate.set()
        await update
    asyncio.run(scenario())
  assert order == ["live", "whole"]


def test_control_without_the_drain_the_update_overtakes_the_live_patch():
  """Permanent control: with the drain disabled the SAME refresh completes
  while the live PATCH is still blocked — an out-of-order sequence pair that
  would degrade the entity in production."""
  from nemo.channel import AnsweredQuestion

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  order: list[str] = []
  gate = asyncio.Event()

  async def worker(state):
    await gate.wait()
    order.append("live")

  async def no_drain(_message_id):
    return None

  def whole(_card):
    order.append("whole")

  entity.update_whole.side_effect = whole
  incoming = build_entity_working_card(answered_questions=[
    AnsweredQuestion(header="Q", question="pick one", answer="A")])
  p1, p2, p3 = _stage_c_patches()
  # (No monotonic patch: see the note above — it freezes asyncio's clock.)
  with p1, p2, p3:
    async def scenario() -> None:
      with mock.patch.object(ch, "_flush_live_answer", new=worker), \
           mock.patch.object(ch, "_drain_live_answer", new=no_drain):
        await ch.live_turn_answer(ref, "typing")
        update = asyncio.create_task(ch.update_turn_card(ref, incoming))
        await asyncio.sleep(0.05)
        assert update.done()
        gate.set()
        await update
    asyncio.run(scenario())
  assert order == ["whole", "live"]


def test_control_without_the_placeholder_prefix_content_is_not_an_extension():
  """The answer element starts as a single space (Lark rejects empty markdown
  content), so every write keeps that leading space — including the Done-time
  full write. This pins the shape both paths share."""
  placeholder = _answer_element(_work_card())["content"]
  assert placeholder == " "
  assert not "final answer".startswith(placeholder)
  assert (" " + "final answer").startswith(placeholder)


def test_stream_turn_answer_is_a_noop_for_a_legacy_ref():
  ch = _entity_channel()
  ref = CardRef(message_id="om_legacy")
  with mock.patch("nemo.lark_channel.preflight.cardkit_stream_enabled",
                  return_value=True):
    assert asyncio.run(ch.stream_turn_answer(ref, "text")) is ref
  assert ch._live_answers == {}


def test_stream_turn_answer_respects_the_stage_c_switch():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  with mock.patch("nemo.lark_channel.preflight.cardkit_stream_enabled",
                  return_value=False):
    asyncio.run(ch.stream_turn_answer(ref, "text"))
  assert entity.method_calls == []


def test_stream_turn_answer_retries_after_a_lark_token_error():
  from nemo.lark import api as lark_api_mod

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = [
    lark_api_mod.CardKitAuthError(99991668, "token expired"), None]
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate:
    out = asyncio.run(ch.stream_turn_answer(ref, "text"))

  assert out is ref
  invalidate.assert_called_once()
  assert entity.refresh_token.call_count == 1
  assert entity.patch_element.call_count == 2
  assert entity.patch_element.call_args.args[1] == {"content": "text"}


def test_stream_turn_answer_gives_up_on_an_edge_403_without_refreshing():
  """An edge/WAF 403 has no X-Request-Id and is transient: it says nothing
  about the token, so no refresh is spent — Done still lands on the card."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = _make_edge_403()
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate:
    assert asyncio.run(ch.stream_turn_answer(ref, "text")) == ref

  invalidate.assert_not_called()
  entity.refresh_token.assert_not_called()
  assert entity.patch_element.call_count == 1


def test_stream_turn_answer_skips_an_answer_over_the_element_cap():
  """Lark caps element content at 100000 chars; an over-cap update is a
  business error, so the reveal must not even try (the Done path already
  has a file fallback for huge bodies)."""
  from nemo.lark_channel import _MAX_STREAM_TEXT_CHARS

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3:
    out = asyncio.run(
      ch.stream_turn_answer(ref, "x" * (_MAX_STREAM_TEXT_CHARS + 1)))

  assert out is ref
  assert entity.method_calls == []


def test_stream_turn_answer_is_a_noop_for_an_entity_unknown_to_this_process():
  ch = _entity_channel()
  ref = CardRef(message_id="om_gone", card_id="card_gone")
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3:
    out = asyncio.run(ch.stream_turn_answer(ref, "text"))
  assert out is ref  # logged, not raised; the Done PUT replaces it


def test_a_failed_live_write_still_puts_done_on_the_same_card():
  """A live-reveal PATCH is best-effort: the Done PUT is the delivery
  guarantee, and it must land on the SAME card (no replacement)."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = RuntimeError("boom")
  p1, p2, p3 = _stage_c_patches()
  with p1, p2, p3:
    assert asyncio.run(ch.stream_turn_answer(ref, "answer")) == ref

  done = build_turn_card("done", body="**answer**", elapsed=3,
                         chat_id=ch.chat_id)
  with mock.patch("nemo.lark_channel.CardEntity.create") as create:
    result = asyncio.run(ch.update_turn_card(ref, done, force=True))

  assert result == ref
  create.assert_not_called()
  entity.update_whole.assert_called_once_with(done)



def test_control_a_generic_business_error_on_the_done_put_replaces_the_card():
  """Control for the classification above: the SAME Done PUT surfacing as an
  unclassified business error IS entity damage and does replace the card —
  proving the non-degrading classes are what avoid the duplicate message."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.update_whole.side_effect = CardKitDegradedError("unclassified")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3 = _card_patches(send_return="om_new")
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity):
    result = asyncio.run(ch.update_turn_card(
      ref, build_turn_card("done", body="**answer**", elapsed=3,
                           chat_id=ch.chat_id), force=True))

  assert result == CardRef(message_id="om_new", card_id="card_new")


# ---------------------------------------------------------------------------
# Merged-forward (folder) expansion
# ---------------------------------------------------------------------------

# What Lark actually puts in a forward's container: a placeholder string, NOT
# json. Verified live 2026-12-21 on a forwarded fork thread.
_FORWARD_CONTAINER = {
  "message_id": "om_box",
  "msg_type": "merge_forward",
  "chat_id": "oc_here",
  "body": {"content": "Merged and Forwarded Message"},
}


def _forwarded(*items) -> list:
  return [_FORWARD_CONTAINER, *items]


def _text_item(message_id: str, text: str, *,
               chat_id: str = "oc_there", thread_id: str = "omt_1") -> dict:
  return {
    "message_id": message_id, "msg_type": "text",
    "chat_id": chat_id, "thread_id": thread_id,
    "body": {"content": json.dumps({"text": text})},
  }


@mock.patch("nemo.lark_channel.lark_api.get_message_items")
def test_a_forwarded_thread_reaches_the_model_with_its_content(mock_items):
  """A forward answers with the container PLUS every forwarded message. The
  model must receive the thread, not the container (2026-12-21: a forwarded
  fork thread arrived as "[folder message: could not parse]")."""
  mock_items.return_value = _forwarded(
    _text_item("om_a", "第一条消息"),
    _text_item("om_b", "第二条消息"),
  )
  out = _expand_merge_forward(TOKEN, "om_box", chat_id="oc_here")
  assert "[Forwarded collection: 2 messages]" in out
  assert "from chat oc_there, thread omt_1" in out
  assert "第一条消息" in out and "第二条消息" in out
  assert "Merged and Forwarded Message" not in out
  assert "could not parse" not in out


@mock.patch("nemo.lark_channel.lark_api.get_message_items")
def test_a_forward_asks_lark_for_the_original_card_json(mock_items):
  """Forwarded items include cards, and a card is lossy without
  card_msg_content_type=user_card_content (a title plus placeholders)."""
  mock_items.return_value = _forwarded(_text_item("om_a", "x"))
  _expand_merge_forward(TOKEN, "om_box")
  assert mock_items.call_args.kwargs["card_msg_content_type"] == (
    lark_api.CARD_MSG_USER_CONTENT)


@mock.patch("nemo.lark_channel.lark_api.get_message_items")
def test_a_forward_with_nothing_forwarded_keeps_the_relay_text(mock_items):
  """Container only: nothing was expanded, so return "" and let the caller
  keep whatever the relay extracted rather than blanking the message."""
  mock_items.return_value = [_FORWARD_CONTAINER]
  assert _expand_merge_forward(TOKEN, "om_box", chat_id="oc_here") == ""


def test_control_parsing_the_container_is_what_lost_a_forward():
  """The pre-fix reader parsed the container's body.content. On a real
  forward that string is the placeholder, so json.loads threw and the
  model got one unreadable line — the container alone can never yield the
  thread."""
  with pytest.raises(json.JSONDecodeError):
    json.loads(_FORWARD_CONTAINER["body"]["content"])


@mock.patch("nemo.lark_channel.lark_api.get_message_items")
def test_a_forwarded_message_is_enriched_end_to_end(mock_items):
  """The _to_incoming wiring: a merge_forward event is replaced by the
  collection, and the source chat is passed so a same-chat forward is not
  mislabelled as coming from elsewhere."""
  mock_items.return_value = _forwarded(_text_item("om_a", "话题里的内容"))
  msg = _to_incoming(
    _make_event(msg_type="merge_forward", text="[folder message]"),
    token=TOKEN)
  assert "话题里的内容" in msg.text
  assert "oc_there" in msg.text


def test_live_meeting_transcript_updates_the_same_card_with_literal_text():
  ch = _entity_channel(chat_mode="topic")
  source = IncomingMessage(chat_id=ch.chat_id, message_id="om_invite")
  ref = CardRef("om_live", "card_live", source.message_id)
  url = "https://vc.larksuite.com/j/870636296"
  delivery = MeetingTranscriptDelivery()

  async def run():
    with mock.patch.object(ch, "send_turn_card_in_thread", return_value=(ref, "thread")) as send, \
         mock.patch.object(ch, "update_turn_card", return_value=ref) as update:
      await ch.update_meeting_transcript(
        source, url, 1767153600, [], [VoiceTranscriptEvent("user", "**半句", False)],
        delivery=delivery, final=False, incomplete=False,
      )
      assert delivery.active_card == ref
      await ch.update_meeting_transcript(
        source, url, 1767153600, [VoiceTranscriptEvent("user", "**整句**")],
        [VoiceTranscriptEvent("assistant", "还没定稿", False)],
        delivery=delivery, final=True, incomplete=False,
      )
      assert delivery.active_card is None
      assert delivery.new_messages == [ref.message_id]
      send.assert_awaited_once()
      update.assert_awaited_once()
      assert send.call_args.args[0] == source.message_id
      live_body = send.call_args.args[1]["body"]["elements"]
      assert "转写中" in live_body[1]["content"]
      assert live_body[2]["text"] == {"tag": "plain_text", "content": "**半句"}
      assert update.call_args.args[0] == ref and update.call_args.kwargs == {"force": True}
      final_elements = update.call_args.args[1]["body"]["elements"]
      assert "未定稿" in final_elements[1]["content"]
      assert "还没定稿" not in json.dumps(final_elements, ensure_ascii=False)
      assert final_elements[3] == {
        "tag": "div", "text": {"tag": "plain_text", "content": "**整句**"},
      }

  asyncio.run(run())


def _cardkit_write_yields_to_voice_loop(monkeypatch, *, offload):
  async def run():
    ch = _entity_channel()
    heartbeat = asyncio.Event()
    asyncio.get_running_loop().call_soon(heartbeat.set)
    worker = mock.Mock(side_effect=lambda *_: time.sleep(0.02))
    monkeypatch.setattr(ch, "_cardkit_run_ops_auth", worker)
    if not offload:
      async def run_inline(*args):
        worker(*args)
      monkeypatch.setattr(ch, "_cardkit_write_in_thread", run_inline)
    await ch._cardkit_apply(mock.Mock(), {})
    worker.assert_called_once()
    return heartbeat.is_set()

  return asyncio.run(run())


def test_cardkit_network_write_yields_to_the_voice_event_loop(monkeypatch):
  assert _cardkit_write_yields_to_voice_loop(monkeypatch, offload=True)


def test_control_inline_cardkit_network_write_blocks_the_voice_event_loop(monkeypatch):
  assert not _cardkit_write_yields_to_voice_loop(monkeypatch, offload=False)


def _cancel_cardkit_mid_write(monkeypatch, *, shield_transaction):
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  update = _work_card(current_tool="Read")

  async def run():
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def write(*_args):
      loop.call_soon_threadsafe(entered.set)
      assert release.wait(timeout=2)

    worker = mock.Mock(side_effect=write)
    monkeypatch.setattr(ch, "_cardkit_run_ops_auth", worker)
    if not shield_transaction:
      monkeypatch.setattr(ch, "update_turn_card", ch._apply_entity_update)
    first = asyncio.create_task(ch.update_turn_card(ref, update, force=False))
    try:
      await asyncio.wait_for(entered.wait(), 2)
      first.cancel()
      await asyncio.sleep(0)
      first.cancel()
      second = asyncio.create_task(ch.update_turn_card(ref, update, force=False))
    finally:
      release.set()
    with pytest.raises(asyncio.CancelledError):
      await first
    assert await second == ref
    assert ch._cardkit_entities[ref.message_id][0] is entity
    return worker.call_count

  return asyncio.run(run())


def test_cancelled_cardkit_writer_commits_the_snapshot_before_the_next_refresh(monkeypatch):
  assert _cancel_cardkit_mid_write(monkeypatch, shield_transaction=True) == 1


def test_control_without_shielded_transaction_repeats_an_already_applied_cardkit_write(monkeypatch):
  assert _cancel_cardkit_mid_write(monkeypatch, shield_transaction=False) == 2


def _start_empty_meeting_transcript():
  channel = _entity_channel()
  source = IncomingMessage(chat_id=channel.chat_id, message_id="om_invite")
  with mock.patch.object(channel, "send_turn_card_in_thread", return_value=(
      CardRef("om_empty", "card_empty", source.message_id), "omt_invite")) as send:
    asyncio.run(channel.update_meeting_transcript(
      source, "https://vc.larksuite.com/j/870636296", 1767153600,
      [], [VoiceTranscriptEvent("user", "", False, "pending")],
      delivery=MeetingTranscriptDelivery(), final=False, incomplete=False,
    ))
  return send


def test_meeting_transcript_waits_for_text_before_posting():
  _start_empty_meeting_transcript().assert_not_awaited()


def test_control_rendering_an_empty_page_posts_a_placeholder(monkeypatch):
  monkeypatch.setattr("nemo.lark_channel._transcript_pages", lambda _details, _fragments: [[]])
  _start_empty_meeting_transcript().assert_awaited_once()


def test_meeting_transcript_discards_a_draft_only_card_when_the_call_ends():
  channel = _entity_channel()
  source = IncomingMessage(chat_id=channel.chat_id, message_id="om_invite")
  ref = CardRef("om_draft", "card_draft", source.message_id)
  delivery = MeetingTranscriptDelivery(active_card=ref)
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value=TOKEN), \
       mock.patch.object(lark_api, "delete_message") as delete, \
       mock.patch.object(channel, "update_turn_card") as update:
    asyncio.run(channel.update_meeting_transcript(
      source, "https://vc.larksuite.com/j/870636296", 1767153600,
      [], [VoiceTranscriptEvent("user", "半句", False)], delivery=delivery, final=True, incomplete=False,
    ))
  delete.assert_called_once_with(TOKEN, ref.message_id)
  update.assert_not_awaited()
  assert delivery.active_card is None and not delivery.new_messages


def test_meeting_transcript_rolls_over_directly_at_the_invitation_and_seals_in_place(monkeypatch):
  channel = _entity_channel()
  source = IncomingMessage(chat_id=channel.chat_id, message_id="om_invite")
  first, second, third = [CardRef(f"om_{i}", f"card_{i}", source.message_id) for i in range(3)]
  delivery = MeetingTranscriptDelivery()
  # A single oversized utterance must be split without losing any characters.
  utterance = "🎧" * 10490 + "最后一句"
  segments = [VoiceTranscriptEvent("user", utterance)]
  monkeypatch.setattr("nemo.lark_channel._TRANSCRIPT_REPLY_INTERVAL", 0)

  async def render():
    with mock.patch.object(channel, "send_turn_card_in_thread", side_effect=[
        (first, "omt_invite"), (second, "omt_invite"), (third, "omt_invite"),
    ]) as send, mock.patch.object(channel, "update_turn_card", return_value=third) as update, \
         mock.patch.object(channel, "_send_transcript_part") as send_text:
      for final in (False, True):
        await channel.update_meeting_transcript(
          source, "https://vc.larksuite.com/j/870636296", 1767153600, segments,
          [VoiceTranscriptEvent("assistant", "未定稿", False)],
          delivery=delivery, final=final, incomplete=False,
        )
      return send, update, send_text

  send, update, send_text = asyncio.run(render())
  assert [call.args[0] for call in send.await_args_list] == [source.message_id] * 3
  first_card, second_card, live_card = [call.args[1] for call in send.await_args_list]
  assert live_card["header"]["title"]["content"] == "通话转写 · 进行中"
  assert "未定稿" in live_card["body"]["elements"][-1]["text"]["content"]
  update.assert_awaited_once()
  assert update.await_args.args[0] == third and update.await_args.kwargs == {"force": True}
  final_card = update.await_args.args[1]
  assert all(not cards.is_card_oversized(card) for card in (first_card, second_card, live_card, final_card))
  assert "".join(card["body"]["elements"][-1]["text"]["content"]
                 for card in (first_card, second_card, final_card)) == utterance
  assert delivery.new_messages == [first.message_id, second.message_id, third.message_id]
  send_text.assert_not_awaited()


def test_meeting_transcript_resumes_after_rollover_send_failure(monkeypatch):
  channel = _entity_channel()
  source = IncomingMessage(chat_id=channel.chat_id, message_id="om_invite")
  first = CardRef("om_first", "card_first", source.message_id)
  second = CardRef("om_second", "card_second", source.message_id)
  delivery = MeetingTranscriptDelivery(active_card=first)
  segments = [VoiceTranscriptEvent("user", "🎧" * 3500), VoiceTranscriptEvent("assistant", "🔊" * 3500)]
  monkeypatch.setattr("nemo.lark_channel._TRANSCRIPT_REPLY_INTERVAL", 0)

  async def render():
    with mock.patch.object(channel, "update_turn_card", return_value=first) as update, \
         mock.patch.object(channel, "send_turn_card_in_thread",
                           side_effect=[RuntimeError("rejected"), (second, "omt_invite")]) as send:
      async def refresh():
        await channel.update_meeting_transcript(
          source, "https://vc.larksuite.com/j/870636296", 1767153600,
          segments, [], delivery=delivery, final=False, incomplete=False,
        )
      with pytest.raises(RuntimeError, match="rejected"):
        await refresh()
      assert delivery.active_card is None and delivery.sealed_fragments == 1
      await refresh()
      return update, send

  update, send = asyncio.run(render())
  update.assert_awaited_once()
  assert update.await_args.args[0] == first and update.await_args.kwargs == {"force": True}
  assert send.await_args_list[0] == send.await_args_list[1]
  assert delivery.active_card == second and delivery.new_messages == [second.message_id]


def test_meeting_transcript_reserves_components_for_live_drafts(monkeypatch):
  channel = _entity_channel()
  source = IncomingMessage(chat_id=channel.chat_id, message_id="om_invite")
  segments = [VoiceTranscriptEvent("user", str(i)) for i in range(97)]
  drafts = [VoiceTranscriptEvent("assistant", "还在说", False)]
  monkeypatch.setattr("nemo.lark_channel._TRANSCRIPT_REPLY_INTERVAL", 0)
  with mock.patch.object(channel, "send_turn_card_in_thread", side_effect=[
      (CardRef("om_1", "card_1", source.message_id), "omt_invite"),
      (CardRef("om_2", "card_2", source.message_id), "omt_invite"),
  ]) as send:
    asyncio.run(channel.update_meeting_transcript(
      source, "https://vc.larksuite.com/j/870636296", 1767153600,
      segments, drafts, delivery=MeetingTranscriptDelivery(), final=False, incomplete=False,
    ))
  first, second = [call.args[1] for call in send.await_args_list]
  assert all(not cards.is_card_oversized(card) for card in (first, second))
  assert first["body"]["elements"][-1]["text"]["content"] == "95"
  assert second["body"]["elements"][-1]["text"]["content"] == "还在说"


def test_final_transcript_fallback_sends_only_the_unsealed_text_to_the_invitation(monkeypatch):
  channel = _entity_channel()
  source = IncomingMessage(chat_id=channel.chat_id, message_id="om_invite")
  ref = CardRef("om_live", "card_live", source.message_id)
  delivery = MeetingTranscriptDelivery(active_card=ref, sealed_fragments=1)
  segments = [VoiceTranscriptEvent("user", "已经定稿的卡"), VoiceTranscriptEvent("assistant", "待写入的正文")]
  monkeypatch.setattr("nemo.lark_channel.lark_auth.get_token", lambda *_: TOKEN)
  monkeypatch.setattr("nemo.lark_channel._TRANSCRIPT_REPLY_INTERVAL", 0)
  with mock.patch.object(channel, "update_turn_card", side_effect=RuntimeError("unavailable")), \
       mock.patch.object(channel, "_retire_stale_card") as retire, \
       mock.patch.object(lark_api, "reply_message", side_effect=[TimeoutError("response lost"), "om_text"]) as send:
    asyncio.run(channel.update_meeting_transcript(
      source, "https://vc.larksuite.com/j/870636296", 1767153600,
      segments, [VoiceTranscriptEvent("assistant", "", False, "pending")],
      delivery=delivery, final=True, incomplete=True,
    ))
  failed, retried = send.call_args_list
  assert failed == retried
  assert failed.args[1] == source.message_id
  assert "待写入的正文" in failed.args[2] and "已经定稿的卡" not in failed.args[2]
  assert "未定稿" in failed.args[2] and "中断" in failed.args[2]
  retire.assert_awaited_once()
  assert retire.await_args.args[0] == ref.message_id
  assert delivery.new_messages == ["om_text"] and delivery.sealed_fragments == 2


@pytest.mark.parametrize("mode, anchor, target", [
  ("group", "", "oc_topic"), ("topic", "", "om_src"), ("group", "om_fork", "om_fork"),
])
def test_diff_posts_preserve_patch_and_destination(mode, anchor, target):
  ch = _build_topic_channel()
  ch._chat_mode = mode
  patch = "diff --git a/x b/x\n-old\n" + "+中文\n" * 2400
  with mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch.object(lark_api, "reply_post") as reply, \
       mock.patch.object(lark_api, "send_post") as send:
    asyncio.run(ch.send_diff(ch.chat_id, patch, "", source_message_id="om_src",
                             thread_anchor=anchor))
  used, unused = (send, reply) if target == ch.chat_id else (reply, send)
  unused.assert_not_called()
  assert used.call_count == 2
  bodies = []
  for i, call in enumerate(used.call_args_list, 1):
    token, destination, post = call.args
    assert (token, destination) == ("t", target)
    assert f"{i}/2" in post and post.endswith("```")
    assert len(lark_api._markdown_post_content(post)) < 28000
    bodies.append(post.split("```diff\n")[1][:-3])
  assert "".join(bodies) == patch


def test_diff_post_failure_reports_in_same_thread():
  ch = _build_topic_channel()
  with mock.patch.object(ch, "_send_markdown_post", side_effect=RuntimeError("failed")), \
       mock.patch.object(ch, "send_text_in_thread") as fallback:
    asyncio.run(ch.send_diff(ch.chat_id, "+ok\n", "", source_message_id="om_src"))
  assert fallback.await_args.args[0] == "om_src"
  assert "/change" in fallback.await_args.args[1]


def test_diff_posts_split_long_lines_and_preserve_markdown_context():
  from nemo.lark_channel import _diff_posts

  posts = _diff_posts("diff --git a/x b/x\n ```\n+text\n" + "+" * 25000 + "\n", "")
  assert len(posts) == 3
  assert "\n ```\n+text\n````" in posts[0]
  assert sum(post.count("+") for post in posts) == 25001
  assert _diff_posts("", "No changes") == ["No changes"]


def test_diff_posts_pack_whole_files_and_isolate_split_files():
  from nemo.lark_channel import _diff_posts

  def file(name, lines):
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n" + "+1234567\n" * lines

  a, b, c = file("a", 1000), file("b", 200), file("c", 1500)
  huge, last = file("large file", 2500), file("last", 3)
  posts = _diff_posts(" 5 files changed\n\n" + a + b + c + huge + last, "")
  assert len(posts) == 5
  assert "5 files changed" in posts[0]
  assert f"**a**\n\n```diff\n{a}```\n\n**b**\n\n```diff\n{b}```" in posts[0]
  assert posts[1].endswith(f"**c**\n\n```diff\n{c}```")
  assert "**large file · 1/2**" in posts[2]
  assert "**large file · 2/2**" in posts[3]
  assert "".join(p.split("```diff\n")[1][:-3] for p in posts[2:4]) == huge
  assert posts[4].endswith(f"**last**\n\n```diff\n{last}```")


@pytest.mark.parametrize("limit, lines", [(50, 1), (8, 1400)])
def test_diff_over_limit_sends_only_a_notice(limit, lines):
  from nemo.lark_channel import _diff_posts

  def file(i):
    return f"diff --git a/{i} b/{i}\n" + "+1234567\n" * lines

  patch = "".join(file(i) for i in range(limit))
  assert "".join(_diff_posts(patch, "")).count("diff --git ") == limit
  posts = _diff_posts(patch + file(limit), "")
  assert len(posts) == 1
  assert "无法显示 diff" in posts[0] and str(limit) in posts[0]
  assert "diff --git" not in posts[0]


def _five_medium_files():
  from nemo.lark_channel import _diff_posts

  patch = "".join(f"diff --git a/{i} b/{i}\n" + "+abcdefgh\n" * 1950 for i in range(5))
  return _diff_posts(patch, "")


def test_diff_files_that_fit_one_serialized_post_stay_whole():
  posts = _five_medium_files()
  assert len(posts) == 5
  for i, post in enumerate(posts):
    assert f"**{i}**" in post and post.count("+abcdefgh\n") == 1950
    assert len(lark_api._markdown_post_content(post).encode()) <= 24000


def test_control_smaller_file_budget_falsely_exceeds_post_limit():
  from nemo import lark_channel

  fits = lark_channel._diff_fits

  def old_budget(blocks, summary):
    return fits(blocks, summary) and len(json.dumps(blocks)) <= 21000

  with mock.patch.object(lark_channel, "_diff_fits", old_budget):
    posts = _five_medium_files()
  assert len(posts) == 1 and "无法显示 diff" in posts[0]
