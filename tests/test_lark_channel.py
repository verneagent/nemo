"""Tests for _to_incoming enrichment and helpers in nemo.lark_channel."""

import asyncio
import json
import urllib.error
from unittest import mock

import pytest

from nemo.agent_factory import MediaVision
from nemo.channel import IncomingMessage
from nemo.lark import card_doc
from nemo.lark.events import LarkEvent, LarkEventStream
from nemo.lark_channel import (
  EDGE_403_COOLDOWN,
  LarkChannel,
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
  build_entity_working_card,
  build_turn_card,
)
from nemo.channel import CardRef
from nemo.lark.cardkit import CardKitDegradedError


def _entity_channel(*, chat_mode: str = "group") -> LarkChannel:
  ch = _build_topic_channel()
  ch._chat_mode = chat_mode
  return ch


def _work_card(
  *,
  status_notice: str = "",
  current_tool: str = "",
  elapsed: int = 0,
  steps: list[ThinkingStep] | None = None,
) -> dict:
  return build_entity_working_card(
    steps=steps or [],
    current_tool=current_tool,
    status_notice=status_notice,
    elapsed=elapsed,
  )


def _card_patches(send_return: str = "om_e1"):
  """The patches that make an entity send succeed."""
  return (
    mock.patch("nemo.lark_channel.preflight.cardkit_ready", return_value=True),
    mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"),
    mock.patch("nemo.lark_channel.lark_auth.invalidate"),
    mock.patch("nemo.lark_channel.lark_api.cardkit_send_entity",
               return_value=send_return),
  )


def _register_entity_card(ch: LarkChannel, card: dict) -> tuple[CardRef, mock.Mock]:
  """Send ``card`` through the entity path and return its ref + entity mock."""
  entity = mock.Mock()
  entity.card_id = "card_1"
  p1, p2, p3, p4 = _card_patches()
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=entity):
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, card))
  assert ref.card_id == "card_1"
  return ref, entity


def test_cardkit_entity_ready_requires_probe_and_a_non_topic_chat():
  ch = _entity_channel()
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=False):
    assert ch.cardkit_entity_ready(ch.chat_id) is False
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True):
    assert ch.cardkit_entity_ready(ch.chat_id) is True
    ch._chat_mode = "topic"
    assert ch.cardkit_entity_ready(ch.chat_id) is False


def test_send_turn_card_returns_an_entity_ref_and_registers_the_writer():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  assert ref == CardRef(message_id="om_e1", card_id="card_1")
  assert ch._cardkit_entities["om_e1"] == (entity, card)


def test_send_turn_card_falls_back_to_legacy_when_the_entity_path_fails():
  ch = _entity_channel()
  card = _work_card(current_tool="Read")
  p1, p2, p3, p4 = _card_patches()
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  side_effect=RuntimeError("scope revoked")), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_legacy") as mock_send:
    ref = asyncio.run(ch.send_turn_card(ch.chat_id, card))

  assert ref == CardRef(message_id="om_legacy")
  sent = mock_send.call_args[0][2]
  # The legacy endpoint's tolerance for CardKit fields was never verified.
  assert "element_id" not in json.dumps(sent)
  assert ch._cardkit_entities == {}


def test_update_turn_card_legacy_ref_uses_the_legacy_paths():
  ch = _entity_channel()
  ref = CardRef(message_id="om_plain")
  card = {"title": "x"}
  with mock.patch.object(
        LarkChannel, "update_progress_card",
        new=mock.AsyncMock(return_value="om_plain")) as progress, \
       mock.patch.object(
        LarkChannel, "update_card",
        new=mock.AsyncMock(return_value="om_plain")) as update:
    asyncio.run(ch.update_turn_card(ref, card))
    asyncio.run(ch.update_turn_card(ref, card, force=True))
  progress.assert_called_once_with("om_plain", card)
  update.assert_called_once_with("om_plain", card)


def test_update_turn_card_patches_only_the_status_element():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  incoming = _work_card(current_tool="Read")
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True):
    result = asyncio.run(ch.update_turn_card(ref, incoming))
  assert result == ref
  entity.patch_element.assert_called_once()
  element_id, payload = entity.patch_element.call_args[0]
  assert element_id == "status"
  assert payload["content"] == "`Read`"
  entity.add_elements.assert_not_called()
  entity.update_whole.assert_not_called()
  assert ch._cardkit_entities["om_e1"][1] == incoming


def test_update_turn_card_appends_new_timeline_steps():
  ch = _entity_channel()
  s0 = ThinkingStep(kind="thinking", content="first")
  card = _work_card(steps=[s0])
  ref, entity = _register_entity_card(ch, card)
  s1 = ThinkingStep(kind="tool", content="Read file.py")
  incoming = _work_card(steps=[s0, s1])
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True):
    asyncio.run(ch.update_turn_card(ref, incoming))
  entity.add_elements.assert_called_once()
  kwargs = entity.add_elements.call_args[1]
  assert kwargs["mode"] == "append"
  assert kwargs["target"] == "timeline"
  assert [el["element_id"] for el in kwargs["elements"]] == ["step_1"]
  entity.patch_element.assert_not_called()
  entity.update_whole.assert_not_called()


def test_update_turn_card_with_no_change_costs_no_request():
  ch = _entity_channel()
  card = _work_card(current_tool="Read")
  ref, entity = _register_entity_card(ch, card)
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True):
    asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Read")))
  entity.patch_element.assert_not_called()
  entity.add_elements.assert_not_called()
  entity.update_whole.assert_not_called()


def test_update_turn_card_puts_the_whole_card_on_a_structural_change():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card(elapsed=1))
  incoming = _work_card(elapsed=25)   # header crosses a threshold
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True):
    asyncio.run(ch.update_turn_card(ref, incoming))
  entity.update_whole.assert_called_once_with(incoming)
  entity.patch_element.assert_not_called()
  entity.add_elements.assert_not_called()


def test_update_turn_card_unknown_entity_replaces_instead_of_patching():
  """An entity message this process has no writer for must NEVER be routed
  to the legacy PATCH (G1) — it is replaced by a fresh entity card."""
  ch = _entity_channel()
  ref = CardRef(message_id="om_unknown", card_id="card_gone")
  card = _work_card(elapsed=30)
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3, p4 = _card_patches(send_return="om_new")
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, card))

  legacy_patch.assert_not_called()
  assert result == CardRef(message_id="om_new", card_id="card_new")
  assert ch._cardkit_entities["om_new"] == (new_entity, card)


def test_update_turn_card_degraded_entity_replaces_the_card():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  incoming = _work_card(current_tool="Bash")
  entity.patch_element.side_effect = CardKitDegradedError("sequence conflict")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3, p4 = _card_patches(send_return="om_new")
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.lark_api.update_card") as legacy_patch:
    result = asyncio.run(ch.update_turn_card(ref, incoming))

  legacy_patch.assert_not_called()
  assert result == CardRef(message_id="om_new", card_id="card_new")


def test_update_turn_card_edge_403_drops_a_progress_refresh():
  ch = _entity_channel()
  card = _work_card()
  ref, entity = _register_entity_card(ch, card)
  incoming = _work_card(current_tool="Read")
  entity.patch_element.side_effect = _make_edge_403()
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True), \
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
  p1, p2, p3, p4 = _card_patches(send_return="om_new")
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    result = asyncio.run(
      ch.update_turn_card(ref, _work_card(current_tool="Read"), force=True))
  assert result == CardRef(message_id="om_new", card_id="card_new")


def test_update_turn_card_genuine_403_replaces_the_card():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = _make_edge_403(request_id="req-real")
  new_entity = mock.Mock()
  new_entity.card_id = "card_new"
  p1, p2, p3, p4 = _card_patches(send_return="om_new")
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity):
    result = asyncio.run(ch.update_turn_card(ref, _work_card(current_tool="Read")))
  assert result == CardRef(message_id="om_new", card_id="card_new")


def test_update_turn_card_auth_401_refreshes_the_entity_token_and_retries():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = [
    urllib.error.HTTPError("u", 401, "Unauthorized", None, None),
    None,
  ]
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True), \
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


def test_control_without_the_strip_the_legacy_fallback_leaks_element_ids():
  """Without ``_strip_element_ids`` the fallback sends CardKit's element_id
  fields to the legacy endpoint — proving the fallback test discriminates."""
  import nemo.lark_channel as lark_channel

  ch = _entity_channel()
  card = _work_card(current_tool="Read")
  p1, p2, p3, p4 = _card_patches()
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  side_effect=RuntimeError("no scope")), \
       mock.patch.object(lark_channel, "_strip_element_ids",
                         lambda value: value), \
       mock.patch("nemo.lark_channel.lark_api.send_card",
                  return_value="om_legacy") as mock_send:
    asyncio.run(ch.send_turn_card(ch.chat_id, card))

  assert "element_id" in json.dumps(mock_send.call_args[0][2])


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
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate"), \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop), \
       mock.patch("nemo.lark_channel.CardEntity.create") as create:
    result = asyncio.run(ch.update_turn_card(ref, done, force=False))

  # Dropped: same handle, no replacement card posted.
  assert result == ref
  create.assert_not_called()


# ---------------------------------------------------------------------------
# Stage B — streaming answer (CARDKIT_PLAN.md §4)
# ---------------------------------------------------------------------------
#
# The answer element exists on every entity working card (blank " " until
# answered). The Done PUT replaces the whole card, so the stream only ever
# targets the working card; these tests pin the one order Lark accepts
# (ON → content → OFF) and the invariant that OFF is attempted on every path.


def _answer_element(card: dict) -> dict:
  for el in card["body"]["elements"]:
    if el.get("element_id") == "answer":
      return el
  raise AssertionError("entity working card has no answer element")


def _stage_b_patches():
  return (
    mock.patch("nemo.lark_channel.preflight.cardkit_stream_enabled",
               return_value=True),
    mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"),
    mock.patch("nemo.lark_channel.lark_auth.invalidate"),
  )


def test_entity_working_card_has_a_blank_answer_element():
  card = _work_card(current_tool="Read")
  assert _answer_element(card)["content"] == " "


def test_stream_turn_answer_closes_streaming_before_the_done_put():
  from nemo.lark_channel import (
    _stream_print_ms, _stream_print_step, _stream_reveal_seconds,
    _stream_settle_seconds)

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  sleeps: list[float] = []

  async def _record_sleep(seconds: float) -> None:
    sleeps.append(seconds)

  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep",
                              new=_record_sleep):
    out = asyncio.run(ch.stream_turn_answer(ref, "final answer"))

  assert out is ref
  # ON → prefix extension → OFF, in that order.
  assert [c[0] for c in entity.method_calls] == [
    "set_settings", "update_content", "set_settings"]
  on = entity.method_calls[0].args[0]["config"]
  assert on["streaming_mode"] is True
  # delay: the typewriter runs to completion instead of having the backlog
  # flushed the moment a later update arrives (the "fast" default).
  sc = on["streaming_config"]
  assert sc["print_strategy"] == "delay"
  assert sc["print_frequency_ms"]["default"] == _stream_print_ms()
  assert sc["print_step"]["default"] == _stream_print_step(
    len("final answer"), _stream_print_ms())
  # ONE prefix extension of the blank placeholder — never a replacement.
  assert entity.method_calls[1].args == ("answer", " final answer")
  # ... and the stream is closed BEFORE the caller's Done PUT.
  assert entity.method_calls[2].args == (
    {"config": {"streaming_mode": False}},)
  # The local snapshot is no longer allowed to believe the answer is blank.
  assert _answer_element(
    ch._cardkit_entities["om_e1"][1])["content"] == " final answer"
  assert ch._cardkit_streaming == set()
  # The reveal is waited out, then a settled pause separates the close from
  # the Done PUT (two repaints in one frame flashed the bubble in dark mode).
  reveal = _stream_reveal_seconds(
    len("final answer"), _stream_print_step(len("final answer"),
                                            _stream_print_ms()),
    _stream_print_ms())
  assert sleeps == [pytest.approx(reveal), pytest.approx(_stream_settle_seconds())]
  assert _stream_settle_seconds() > 0


def test_stream_print_step_reveals_in_about_the_target_seconds():
  from nemo.lark_channel import (
    _STREAM_TARGET_SECONDS,
    _stream_print_step,
    _stream_reveal_seconds,
  )

  assert _stream_print_step(0, freq_ms=70) == 1
  assert _stream_reveal_seconds(0, 1, freq_ms=70) == 0.0
  for chars in (1, 10, 200, 700, 5000, 100_000):
    step = _stream_print_step(chars, freq_ms=70)
    assert step >= 1
    seconds = _stream_reveal_seconds(chars, step, freq_ms=70)
    # At most one tick over the target, never far under it for long text.
    assert seconds <= _STREAM_TARGET_SECONDS + 0.07
    if chars >= 200:
      assert seconds >= _STREAM_TARGET_SECONDS * 0.75


def test_stream_turn_answer_waits_out_the_typewriter_before_returning():
  """The sleep IS the animation: the Done PUT that follows replaces the card
  instantly, so returning before the platform finished typing is precisely
  the "answer appears all at once" defect."""
  from nemo.lark_channel import (
    _stream_print_step, _stream_reveal_seconds, _stream_settle_seconds)

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  delays: list[float] = []

  async def record(delay: float) -> None:
    delays.append(delay)

  text = "a" * 700
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=record):
    asyncio.run(ch.stream_turn_answer(ref, text))

  updates = [c.args[1] for c in entity.method_calls
             if c[0] == "update_content"]
  assert updates == [" " + text]  # one prefix extension of the placeholder
  expected = _stream_reveal_seconds(700, _stream_print_step(700, 70), 70)
  # Reveal first, then the settled pause before the Done PUT.
  assert delays == [pytest.approx(expected),
                    pytest.approx(_stream_settle_seconds())]
  assert expected > 3.0  # the reveal is actually waited out


def test_control_without_the_settle_pause_close_and_done_share_a_frame(
    monkeypatch):
  """The pause exists because close + replace in the same frame repainted a
  dark-mode bubble white. With the knob at 0 there is NO second sleep —
  this is the pre-fix behaviour, kept as a permanent control."""
  from nemo.lark_channel import _stream_settle_seconds

  monkeypatch.setenv("NEMO_CARDKIT_STREAM_SETTLE_SECONDS", "0")
  assert _stream_settle_seconds() == 0.0

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  delays: list[float] = []

  async def record(delay: float) -> None:
    delays.append(delay)

  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep", new=record):
    asyncio.run(ch.stream_turn_answer(ref, "a" * 700))

  assert len(delays) == 1  # the reveal only
  # The close still happens — the pause is the only thing missing.
  assert entity.method_calls[-1].args == (
    {"config": {"streaming_mode": False}},)


# --- Stage B: patch-driven reveal (no streaming_mode) ----------------------
#
# Exiting streaming_mode repaints the whole card white for one frame in dark
# mode (measured 2026-12-12), and a card that never streams never flashes.
# Patch mode grows the answer element through attribute updates instead.

def _patch_mode(monkeypatch):
  monkeypatch.setenv("NEMO_CARDKIT_STREAM_MODE", "patch")


def test_patch_mode_grows_the_answer_without_ever_streaming(monkeypatch):
  from nemo.lark_channel import _patch_tick_ms

  _patch_mode(monkeypatch)
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep",
                              new=_async_noop):
    out = asyncio.run(ch.stream_turn_answer(ref, "final answer"))

  assert out is ref
  # No streaming_mode at all: entering or leaving it is what flashes.
  assert entity.set_settings.call_count == 0
  assert entity.update_content.call_count == 0
  contents = [c.args[1]["content"] for c in entity.method_calls
              if c[0] == "patch_element"]
  assert len(contents) >= 2
  # Growing prefixes of the placeholder + answer, ending with the full text.
  assert contents[-1] == " final answer"
  assert all(contents[i].startswith(contents[i - 1])
             for i in range(1, len(contents)))
  assert all(c.startswith(" ") for c in contents)
  # The cadence is Lark's per-card cap, not faster.
  assert _patch_tick_ms() >= 100
  assert ch._cardkit_streaming == set()


def test_patch_mode_rate_limit_finishes_the_reveal_in_one_update(monkeypatch):
  from nemo.lark.api import CardKitRateLimitError

  _patch_mode(monkeypatch)
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = [
    CardKitRateLimitError(230020, "too many updates"), None]
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep",
                              new=_async_noop):
    assert asyncio.run(ch.stream_turn_answer(ref, "a" * 500)) is ref

  assert entity.patch_element.call_count == 2
  assert entity.patch_element.call_args.args[1] == {"content": " " + "a" * 500}


def test_patch_mode_failure_abandons_without_raising(monkeypatch):
  _patch_mode(monkeypatch)
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.patch_element.side_effect = RuntimeError("boom")
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3:
    assert asyncio.run(ch.stream_turn_answer(ref, "answer")) is ref
  assert entity.set_settings.call_count == 0  # nothing to close
  assert ch._cardkit_streaming == set()


def test_control_native_mode_still_uses_streaming_mode(monkeypatch):
  """Without the mode switch the native typewriter path is unchanged."""
  monkeypatch.delenv("NEMO_CARDKIT_STREAM_MODE", raising=False)
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, mock.patch("nemo.lark_channel.asyncio.sleep",
                              new=_async_noop):
    asyncio.run(ch.stream_turn_answer(ref, "answer"))
  assert entity.set_settings.call_count == 2  # ON and OFF
  assert entity.patch_element.call_count == 0


def test_control_without_the_placeholder_prefix_the_update_is_not_an_extension():
  """Lark types only a prefix EXTENSION ("当新旧文本前缀不同时，全量文本将直接
  上屏输出"). The answer element starts as a single space; sending the bare
  text would be a full replacement rendered instantly. This control keeps
  the "streamed content starts with the placeholder" pin meaningful."""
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
  assert ch._cardkit_streaming == set()


def test_stream_turn_answer_respects_the_stage_b_switch():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  with mock.patch("nemo.lark_channel.preflight.cardkit_stream_enabled",
                  return_value=False):
    asyncio.run(ch.stream_turn_answer(ref, "text"))
  assert entity.method_calls == []


def test_stream_turn_answer_turns_streaming_off_when_the_update_fails():
  """A failed content update must never leave streaming ON — the Done PUT
  follows, and an open stream is exactly the state invariant 4 forbids."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.update_content.side_effect = RuntimeError("boom")
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3:
    asyncio.run(ch.stream_turn_answer(ref, "text"))  # must not raise

  assert [c[0] for c in entity.method_calls] == [
    "set_settings", "update_content", "set_settings"]
  assert entity.method_calls[-1].args == (
    {"config": {"streaming_mode": False}},)
  assert ch._cardkit_streaming == set()


def test_stop_turn_answer_stream_closes_an_open_stream():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  ch._cardkit_streaming.add("card_1")
  entity.reset_mock()
  asyncio.run(ch.stop_turn_answer_stream(ref))

  assert entity.method_calls == [
    mock.call.set_settings({"config": {"streaming_mode": False}})]
  assert ch._cardkit_streaming == set()


def test_stop_turn_answer_stream_is_a_noop_without_an_open_stream():
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  asyncio.run(ch.stop_turn_answer_stream(ref))
  assert entity.method_calls == []


def test_a_whole_put_clears_the_stream_marker():
  """Q1: the platform resets streaming on a whole PUT; the local marker must
  not keep claiming the stream is open afterwards."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  ch._cardkit_streaming.add("card_1")
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3:
    asyncio.run(ch.update_turn_card(
      ref, build_turn_card("done", body="answer"), force=True))
  assert entity.update_whole.called
  assert ch._cardkit_streaming == set()


def test_control_content_update_before_enabling_streaming_is_rejected():
  """Enforces Lark's real rule (300309 without streaming_mode ON) so the
  order above is demonstrably load-bearing, not stylistic."""
  from nemo.lark.api import CardKitError

  class _RuleEntity:
    card_id = "card_rule"

    def __init__(self) -> None:
      self.streaming = False
      self.text = ""

    def set_settings(self, settings: dict) -> None:
      self.streaming = bool(settings["config"]["streaming_mode"])

    def update_content(self, _element_id: str, text: str) -> None:
      if not self.streaming:
        raise CardKitError(300309, "streaming mode not enabled")
      self.text = text

  entity = _RuleEntity()
  with pytest.raises(CardKitError):
    entity.update_content("answer", "hello")
  entity.set_settings({"config": {"streaming_mode": True}})
  entity.update_content("answer", "hello")
  assert entity.text == "hello"


# --- Stage B: failures that must NOT replace the card ----------------------

def test_update_turn_card_a_lark_token_error_refreshes_and_retries():
  """Lark reports an expired token as a JSON-body business code
  (99991663), not an HTTP 401 — the entity transport must classify it as an
  auth problem and retry, never as entity damage (which would replace a
  perfectly good card)."""
  from nemo.lark import api as lark_api_mod

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.patch_element.side_effect = [
    lark_api_mod.CardKitAuthError(99991663, "token expired"), None]
  with mock.patch("nemo.lark_channel.preflight.cardkit_ready",
                  return_value=True), \
       mock.patch("nemo.lark_channel.lark_auth.get_token", return_value="t"), \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate:
    result = asyncio.run(
      ch.update_turn_card(ref, _work_card(current_tool="Read")))

  assert result == ref
  invalidate.assert_called_once()
  entity.refresh_token.assert_called_once_with("t")
  assert entity.patch_element.call_count == 2


def test_stream_turn_answer_retries_after_a_lark_token_error():
  from nemo.lark import api as lark_api_mod

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.set_settings.side_effect = [
    lark_api_mod.CardKitAuthError(99991668, "token expired"), None, None]
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate, \
       mock.patch("nemo.lark_channel.asyncio.sleep", new=_async_noop):
    out = asyncio.run(ch.stream_turn_answer(ref, "text"))

  assert out is ref
  invalidate.assert_called_once()
  assert entity.refresh_token.call_count == 1
  # The retried ON succeeded, so the reveal ran: one prefix extension of
  # the blank placeholder.
  contents = [c.args[1] for c in entity.method_calls
              if c[0] == "update_content"]
  assert contents == [" text"]
  # The failed attempt and the retry both turn streaming ON; the successful
  # retry then closes it, before the caller's Done PUT.
  settings = [c.args[0]["config"] for c in entity.method_calls
              if c[0] == "set_settings"]
  assert [cfg["streaming_mode"] for cfg in settings] == [True, True, False]
  assert ch._cardkit_streaming == set()


def test_stream_turn_answer_gives_up_on_an_edge_403_without_refreshing():
  """An edge/WAF 403 has no X-Request-Id and is transient: it says nothing
  about the token, so the budget must not be spent on a refresh — the
  animation is dropped and Done lands on the same card."""
  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.update_content.side_effect = _make_edge_403()
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3, \
       mock.patch("nemo.lark_channel.lark_auth.invalidate") as invalidate:
    assert asyncio.run(ch.stream_turn_answer(ref, "text")) == ref

  invalidate.assert_not_called()
  entity.refresh_token.assert_not_called()
  assert entity.update_content.call_count == 1
  assert entity.method_calls[-1].args == (
    {"config": {"streaming_mode": False}},)
  assert ch._cardkit_streaming == set()


def test_stream_turn_answer_skips_an_answer_over_the_element_cap():
  """Lark caps element content at 100000 chars; an over-cap update is a
  business error, so the stream must not even try (the Done path already
  has a file fallback for huge bodies)."""
  from nemo.lark_channel import _MAX_STREAM_TEXT_CHARS

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3:
    out = asyncio.run(
      ch.stream_turn_answer(ref, "x" * (_MAX_STREAM_TEXT_CHARS + 1)))

  assert out is ref
  assert entity.method_calls == []


def test_stream_turn_answer_is_a_noop_for_an_entity_unknown_to_this_process():
  ch = _entity_channel()
  ref = CardRef(message_id="om_gone", card_id="card_gone")
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3:
    out = asyncio.run(ch.stream_turn_answer(ref, "text"))
  assert out is ref  # logged, not raised; the Done PUT replaces it


def test_a_streaming_off_failure_still_puts_done_on_the_same_card():
  """300309 says the STREAMING setting was off — the entity itself is
  healthy. Stage B gives up on the animation, and the Done PUT must land
  on the SAME card (no replacement, no duplicate message)."""
  from nemo.lark import api as lark_api_mod

  ch = _entity_channel()
  ref, entity = _register_entity_card(ch, _work_card())
  entity.reset_mock()
  entity.update_content.side_effect = lark_api_mod.CardKitStreamingOffError(
    300309, "streaming mode not enabled")
  p1, p2, p3 = _stage_b_patches()
  with p1, p2, p3:
    assert asyncio.run(ch.stream_turn_answer(ref, "answer")) == ref

  done = build_turn_card("done", body="**answer**", elapsed=3,
                         chat_id=ch.chat_id)
  with mock.patch("nemo.lark_channel.CardEntity.create") as create:
    result = asyncio.run(ch.update_turn_card(ref, done, force=True))

  assert result == ref
  create.assert_not_called()
  entity.update_whole.assert_called_once_with(done)
  assert ch._cardkit_streaming == set()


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
  p1, p2, p3, p4 = _card_patches(send_return="om_new")
  with p1, p2, p3, p4, \
       mock.patch("nemo.lark_channel.CardEntity.create",
                  return_value=new_entity):
    result = asyncio.run(ch.update_turn_card(
      ref, build_turn_card("done", body="**answer**", elapsed=3,
                           chat_id=ch.chat_id), force=True))

  assert result == CardRef(message_id="om_new", card_id="card_new")
