"""Prepare Lark meeting context and resolve browser voice targets."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from functools import partial
import json
import logging
import re
from urllib.parse import urlsplit

from ..channel import IncomingMessage, MeetingContext, MeetingPrompt
from ..types import JsonObject

log = logging.getLogger(__name__)

MEETING_POLICY = (
  "A current, verified Lark Video Chat card posted directly to this chat normally "
  "invites you to join the meeting. Decide based on the conversation, including "
  "any request to wait, skip, or use a particular way to join. A forwarded card, "
  "shared meeting link, or meeting number is ordinary context unless the user "
  "expressly asks you to join. A natural-language invitation is sufficient. "
  "Nemo joins meetings only through the current turn's browser voice tool. "
  "If the tool fails, report its error and end the join attempt. If browser "
  "voice is unavailable or the user requests a different join method, explain "
  "the limitation when asked to join."
)

_NUMBER = re.compile(r"[0-9]{3}[ \t]?[0-9]{3}[ \t]?[0-9]{3}")
_LABELLED_NUMBER = re.compile(
  r"(?im)^[ \t]*(?:会议\s*(?:id|号)|meeting\s*(?:id|no\.?))[ \t]*[:：][ \t]*"
  r"([0-9]{3}[ \t]?[0-9]{3}[ \t]?[0-9]{3})[ \t]*$"
)
_URL = re.compile(r"https://[^\s<>，。；、]+")
_HOST = re.compile(r"vc(?:-[a-z0-9]+)?\.larksuite\.com|vc\.feishu\.cn")
_JOIN = re.compile(
  r"^(?:(?P<command>/meeting[ \t]+join)|(?:请[ \t]*)?(?:(?:你|帮我)[ \t]*)?(?:来[ \t]*)?加入"
  r"(?:(?:这[个场])?(?:飞书|Lark)?(?P<meeting_zh>会议))?(?:一下)?"
  r"|join(?:[ \t]+(?:the[ \t]+)?(?P<meeting_en>meeting))?)"
  r"(?=[ \t:：，,。.!！0-9]|https://|$)[ \t:：，,。.!！]*(?P<target>.*)$",
  re.IGNORECASE,
)


def _number(value: str) -> str:
  if not _NUMBER.fullmatch(value):
    return ""
  return "".join(value.split())


def _number_url(number: str) -> str:
  return f"https://vc.larksuite.com/j/{number}"


def _candidates(text: str) -> dict[str, str]:
  whole_number = _number(text.strip())
  if whole_number:
    return {whole_number: _number_url(whole_number)}
  numbers = {_number(match): _number_url(_number(match))
             for match in _LABELLED_NUMBER.findall(text)}
  for link in _URL.findall(text):
    try:
      url = urlsplit(link.rstrip(".,)!]}"))
    except ValueError:
      continue
    match = re.fullmatch(r"/j/([0-9]{9})/?", url.path)
    if url.scheme == "https" and _HOST.fullmatch(url.netloc) and match:
      numbers[match[1]] = url.geturl()
  return numbers


def _live_join_requested(match: re.Match[str] | None) -> bool:
  if match is None:
    return False
  target = match["target"].strip()
  if not target.endswith(("?", "？", "吗", "么")):
    return True
  # A question marker attached to the meeting ID or link can still be
  # an invitation. Prose after the target is a question for the active call.
  target = target.rstrip("?？").strip()
  return bool(_number(target) or _LABELLED_NUMBER.fullmatch(target)
              or (_URL.fullmatch(target) and _candidates(target)))


def parse_card(card: JsonObject, message: IncomingMessage) -> tuple[str, bool]:
  """Read only the actual card returned by Lark, in the triggering chat."""
  if (card.get("msg_type") != "video_chat" or card.get("chat_id") != message.chat_id
      or card.get("message_id") != message.message_id or card.get("deleted")):
    return "", False
  sender = card.get("sender")
  if not isinstance(sender, dict) or sender.get("sender_type") != "user":
    return "", False
  if sender.get("id_type") == "open_id" and sender.get("id") != message.sender_id:
    return "", False
  body = card.get("body")
  if not isinstance(body, dict):
    return "", False
  content = body.get("content")
  if not isinstance(content, str):
    return "", False
  try:
    value = json.loads(content)
  except json.JSONDecodeError:
    log.warning("Invalid meeting card JSON for %s", message.message_id)
    return "", False
  if not isinstance(value, dict):
    return "", False
  raw_number = value.get("meet_number")
  number = _number(raw_number) if isinstance(raw_number, str) else ""
  return number, value.get("end_time") not in (None, "", 0, "0")


class MeetingMessages:
  def __init__(self, load_card: Callable[[str], JsonObject]):
    self._load_card = load_card
    self._recent: OrderedDict[str, tuple[str, dict[str, str]]] = OrderedDict()
    self._handled: OrderedDict[str, None] = OrderedDict()

  def request(self, message: IncomingMessage, text: str, *, addressed: bool,
              allow_voice: bool = False, explicit_only: bool = False,
              ) -> MeetingPrompt | None:
    if message.is_internal or not message.sender_id or not message.message_id:
      return None
    if message.msg_type == "video_chat":
      return partial(self._prompt, message, allow_voice=allow_voice)
    if message.msg_type not in ("text", "post"):
      return None
    text = text.strip()
    match = _JOIN.fullmatch(text)
    direct = _candidates(text)
    self._remember_targets(message, direct)
    if not addressed and not (match and match["command"]):
      return None
    if explicit_only and not _live_join_requested(match):
      return None
    if match and match["target"]:
      candidates = _candidates(match["target"])
    elif direct:
      candidates = direct
    elif message.parent_id:
      thread, quoted = self._recent.get(message.parent_id, ("", {}))
      candidates = quoted if thread == message.thread_id else {}
    else:
      candidates = next((items for thread, items in reversed(self._recent.values())
                         if thread == message.thread_id), {})
    number = next(iter(candidates)) if len(candidates) == 1 else ""
    bare_share = _number(text) or _LABELLED_NUMBER.fullmatch(text) or _URL.fullmatch(text)
    if number and not bare_share and (match or not text.startswith("/")):
      voice_url = candidates[number] if allow_voice else ""
      return partial(self._prompt, message, number, request_text=text,
                     voice_url=voice_url)
    if match is None:
      return None
    if not any(match[key] for key in ("command", "meeting_zh", "meeting_en")):
      return None
    return partial(self._prompt, message, number)

  def _remember_targets(self, message: IncomingMessage, targets: dict[str, str]) -> None:
    if targets and message.message_id not in self._recent:
      self._recent[message.message_id] = (message.thread_id, targets)
      if len(self._recent) > 64:
        self._recent.popitem(last=False)

  def _remember_action(self, message_id: str) -> bool:
    if message_id in self._handled:
      return False
    self._handled[message_id] = None
    if len(self._handled) > 256:
      self._handled.popitem(last=False)
    return True

  async def _prompt(
    self, message: IncomingMessage, number: str = "", *, allow_voice: bool = False,
    voice_url: str = "", request_text: str = "",
  ) -> MeetingContext | None:
    if not self._remember_action(message.message_id):
      return None
    if message.msg_type == "video_chat":
      try:
        number = await asyncio.to_thread(self._active_card_number, message)
      except Exception as exc:
        log.warning("Meeting card lookup failed for message %s", message.message_id,
                    exc_info=True)
        return MeetingContext(f"Lark Video Chat card could not be used to join. {exc}")
      url = _number_url(number)
      self._remember_targets(message, {number: url})
      context = f"A verified, active Lark Video Chat card was posted for meeting {number}."
      if allow_voice:
        voice_url = url
    else:
      if not number:
        return MeetingContext("The user asked to join a Lark meeting. Ask for one meeting number or link.")
      context = (f"{request_text}\n\nLark meeting available in this conversation: {number}. "
                 "Decide from the user's message whether they want you to join."
                 if request_text else f"The user expressly asked to join Lark meeting {number}.")
    if voice_url:
      return MeetingContext(context, voice_url)
    return MeetingContext(
      f"{context}\nBrowser voice is unavailable in this turn. If the user is "
      "inviting you to join, explain that browser voice is available to the "
      "operator in the main Codex conversation."
    )

  def _active_card_number(self, message: IncomingMessage) -> str:
    number, ended = parse_card(self._load_card(message.message_id), message)
    if not number:
      raise ValueError("Could not read the meeting number from this Lark card.")
    if ended:
      raise ValueError("This Lark meeting has already ended.")
    return number


if __name__ == "__main__":
  raise SystemExit("Nemo joins Lark meetings through the browser voice tool in the current turn.")
