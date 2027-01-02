"""Main agent loop — event-driven message processing.

Wires together:
- Lark event stream (lark.events) — receives messages via WebSocket 长连接
- Command dispatch (commands) — built-in /clear, /model, etc.
- SDK turn execution (turn) — Claude Agent SDK
- Signal monitoring (monitor) — /esc, handback detection
- Card presentation (cards) — unified turn card
- Permission bridge (permissions) — button card + reaction approval
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import os
import re
import signal
import time
import urllib.error
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable

from . import cards, commands, git_diff, messages, monitor, shell_command, turn_cards
from .agent_factory import (
  AGENT_KINDS, AgentKind, ModelCatalog, build_coding_agent, is_model_compatible,
  model_catalog_for_agent,
)
from .coding_agent import (
  CodingAgent, EffortOptions, EndpointConfig, SteerReceipt,
  unknown_steer_message,
)
from .channel import (
  CardRef, Channel, IncomingMessage, MeetingPrompt, MeetingTranscriptDelivery, MeetingVoiceTool, TurnCardCtx,
)
from .fork import (
  FORK_ACTION_PREFIXES, FORK_OPEN_PREFIX, ForkManager, ForkSession,
  build_listing_card, fork_listing_markdown,
)
from .config import load_credentials
from .db import Database, is_truncated_text
from .lark_channel import LarkChannel
from .types import JsonObject
from .turn import (
  AnswerDeltaEvent, AnswerEvent, BackgroundTaskDoneEvent,
  BackgroundTurnDoneEvent, CompactNoticeEvent, CompactStartedEvent, DoneEvent,
  ProgressEvent, RateLimitNoticeEvent, SessionAllocatedEvent, StaleLeakNoticeEvent, TaskDoneEvent,
  TaskStartedEvent, TurnEvent, VoiceMediaEndedEvent, VoiceMediaStartedEvent, VoiceTextReplyEvent, VoiceTranscriptEvent,
)
from .watches import Watch, WatchManager, watch_done_prompt

log = logging.getLogger(__name__)

if TYPE_CHECKING:
  from .sessions import SessionDeleteResult

_USER_MESSAGE_EVENT_TYPES = {"", "message", "im.message.receive_v1"}
_COMPACT_FAILURE_MARKERS = (
  "remote compact",
  "responses/compact",
  "pre-sampling compact",
  "failed to run pre-sampling compact",
  "error running remote compact task",
)
_CODEX_BACKEND_FAILURE_MARKERS = (
  "chatgpt.com/backend-api/codex/responses",
  "failed to connect to websocket",
  "tls handshake eof",
  "authorizationrequired",
)
# The main turn and a /fork branch share the live-card rules: the rollover
# threshold, the progress throttle (per transport) and the elapsed clock.
# They live in ``turn_cards`` because ``fork`` must not import this module
# (cycle). Aliased here so the existing call sites and tests
# (``mock.patch("nemo.agent.TURN_CARD_ROLLOVER_BYTE_LIMIT")``,
# ``mock.patch("nemo.agent.CARDKIT_CLOCK_INTERVAL")``,
# ``mock.patch("nemo.agent._run_elapsed_clock")`) keep working.
TURN_CARD_ROLLOVER_BYTE_LIMIT = turn_cards.TURN_CARD_ROLLOVER_BYTE_LIMIT
CARDKIT_PROGRESS_MIN_INTERVAL = turn_cards.CARDKIT_PROGRESS_MIN_INTERVAL
CARDKIT_CLOCK_INTERVAL = turn_cards.CARDKIT_CLOCK_INTERVAL
_ElapsedClock = turn_cards.ElapsedClock
_run_elapsed_clock = turn_cards.run_elapsed_clock


@dataclasses.dataclass
class _TurnCardSegment:
  message_id: str
  start_index: int
  end_index: int = 0


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------

_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]\n]+\]\([^)]+\)")
_TABLE_LINE_RE = re.compile(r"^\s*\|(?:[^|\n]+\|){1,}.*$")
_NUMBERED_LIST_RE = re.compile(r"\s*\d+[.)]\s+")
_BULLET_LIST_RE = re.compile(r"\s*[-*+]\s+")
_HEADING_RE = re.compile(r"\s{0,3}#{1,6}\s+\S")
_SETEXT_HEADING_UNDERLINE_RE = re.compile(r"\s{0,3}(?:=+|-+)\s*$")
_CONTROL_TAG_RE = re.compile(r"</?[a-zA-Z][^>\n]*>")
_EMPHASIS_RES = (
  re.compile(r"(?<!\*)\*\*[^*\n]+\*\*(?!\*)"),
  re.compile(r"(?<!\*)\*[^*\n]+\*(?!\*)"),
  re.compile(r"(?<!_)__[^_\n]+__(?!_)"),
  re.compile(r"(?<![\w_])_[^_\n]+_(?![\w_])"),
  re.compile(r"~~[^~\n]+~~"),
)


def _should_send_plain_text(text: str) -> bool:
  """Return True only for short, unformatted natural-language replies."""
  stripped = text.strip()
  if not stripped:
    return True

  if len(stripped) > 280:
    return False
  if "```" in stripped:
    return False
  if _INLINE_CODE_RE.search(stripped):
    return False
  if any(regex.search(stripped) for regex in _EMPHASIS_RES):
    return False
  if _MARKDOWN_LINK_RE.search(stripped):
    return False
  if _CONTROL_TAG_RE.search(stripped):
    return False

  lines = stripped.splitlines()
  if len(lines) > 6:
    return False

  non_empty_lines = [line.strip() for line in lines if line.strip()]
  if not non_empty_lines:
    return True

  if any(_HEADING_RE.match(line) for line in non_empty_lines):
    return False
  for prev_line, line in zip(non_empty_lines, non_empty_lines[1:]):
    if prev_line and _SETEXT_HEADING_UNDERLINE_RE.match(line):
      return False
  if any(line.startswith("> ") for line in non_empty_lines):
    return False
  if any(_TABLE_LINE_RE.match(line) for line in non_empty_lines):
    return False
  if "\n\n" in stripped:
    return False

  for line in non_empty_lines:
    if _BULLET_LIST_RE.match(line) or _NUMBERED_LIST_RE.match(line):
      return False

  if len(non_empty_lines) >= 4:
    return False

  return True


def _format_turn_error_message(message: str) -> str:
  """Add operator guidance for known recoverable SDK failure modes."""
  lower = message.lower()
  if "Recommended recovery:" in message:
    return message
  if "prefill memory guard" in lower:
    return (
      "The model provider rejected this prompt because its prefill KV memory "
      "would exceed the server's memory-guard limit. Nemo automatically "
      "attempted one compaction and retry, but the request was still "
      "rejected.\n\n"
      "Send your message again after the server frees memory, run `/compact` "
      "to try compacting again, or use `/clear` (then `/session recall` to "
      "restore a summary if needed) to start with a smaller context.\n\n"
      f"Original error: {message}"
    )
  if _is_compact_failure_message(message):
    return (
      "Session compaction failed. The current coding-agent context is large "
      "enough that the agent must compact it before continuing, but the remote "
      "compact request failed. Session memory is still preserved; retrying may "
      "succeed if this was a transient backend/network issue.\n\n"
      "If it keeps failing, run `/clear` only when you explicitly want to start "
      "a fresh session, then use `/session recall` to restore a summary from "
      "the previous session.\n\n"
      f"Original error: {message}"
    )
  if "empty response" in lower:
    return (
      "The model returned an empty response (no text, thinking, or tool use) "
      "on both attempts. This is usually a transient model/provider hiccup, "
      "not a problem with your request.\n\n"
      "Please send your message again to retry; if it keeps happening, try "
      "switching to a different model with `/model`.\n\n"
      f"Original error: {message}"
    )
  if "incomplete turn" in lower:
    return (
      "The model's turn stopped midway: it had started working (exploring, "
      "editing, reasoning) but the response ended before it produced a final "
      "answer — often an upstream cut on a proxied model. The work already "
      "done is preserved, and it was retried once automatically.\n\n"
      "Please send your message again to continue the job; if it keeps "
      "stopping midway, try switching to a different model with `/model`.\n\n"
      f"Original error: {message}"
    )
  if any(marker in lower for marker in _CODEX_BACKEND_FAILURE_MARKERS):
    return (
      "Codex could not connect to the ChatGPT Codex backend. This is usually "
      "a transient network/login/backend issue, not a project or Lark card "
      "problem.\n\n"
      "Recommended recovery: retry once if this just happened. If it repeats, "
      "switch to `/agent claude` and pick a working preset with "
      "`/model deepseek-v4-pro` (then Submit), or refresh the Codex/ChatGPT "
      "login before using Codex again.\n\n"
      f"Original error: {message}"
    )
  return message


def _is_compact_failure_message(message: str) -> bool:
  lower = message.lower()
  return any(marker in lower for marker in _COMPACT_FAILURE_MARKERS)


def _is_user_message_event(msg: IncomingMessage) -> bool:
  """Return True for events that represent user-authored chat messages."""
  return msg.event_type in _USER_MESSAGE_EVENT_TYPES


def _ignore_user_sender(
  msg: IncomingMessage, bot_open_id: str, operator_open_id: str, member_roles: dict[str, str],
) -> bool:
  from .guests import is_authorized_sender

  if msg.msg_type == "sticker" or (bot_open_id and msg.sender_id == bot_open_id):
    return True
  if not msg.is_internal and operator_open_id and not is_authorized_sender(
      msg.sender_id, operator_open_id, member_roles):
    log.info("Skipping: unauthorized sender %s (operator=%s)", msg.sender_id, operator_open_id)
    return True
  return False


_MERGE_GROUP_USER = "user"
_MERGE_GROUP_INTERNAL = "internal"


def _merge_group(msg: IncomingMessage) -> str:
  """The merge bucket a text message belongs to.

  Only messages of the SAME origin merge, because a merged message keeps a
  single ``sender_id``. Folding an internal message (sender "") together with
  a user's text produced a batch the authorization check then rejected as an
  unknown sender — silently dropping the user's real message with it
  (2026-10-29, oc_956058b1…: "继续给我盯一下" vanished because it was merged
  behind a stranded background-task notification).
  """
  return _MERGE_GROUP_INTERNAL if msg.is_internal else _MERGE_GROUP_USER


def _merge_text_group(msgs: list[IncomingMessage]) -> IncomingMessage | None:
  """Merge one same-origin group of text messages, or None for an empty one."""
  if not msgs:
    return None
  if len(msgs) == 1:
    return msgs[0]
  lines = [f"[用户在上一轮工作期间发送了 {len(msgs)} 条消息]"]
  for m in msgs:
    lines.append(m.text.strip())
  base = msgs[0]
  return IncomingMessage(
    event_type=base.event_type,
    chat_id=base.chat_id,
    chat_type=base.chat_type,
    sender_id=base.sender_id,
    message_id=msgs[-1].message_id,
    msg_type="text",
    text="\n".join(lines),
    mentions=base.mentions,
    create_time=msgs[-1].create_time,
    raw=base.raw,
    is_internal=base.is_internal,
    is_batch=True,
  )


def _merge_pending(
  pending: list[IncomingMessage], *, separate: set[str] | None = None,
) -> IncomingMessage | tuple[IncomingMessage | None, list[IncomingMessage]] | None:
  """Merge multiple pending messages into a single IncomingMessage.

  Messages collected during a turn are combined so that the coding agent
  receives one turn instead of N separate turns.  A short header tells
  the model how many messages were merged.
  """
  if not pending:
    return None
  if len(pending) == 1:
    return pending[0]

  # Separate regular text messages from non-text (commands, card actions, etc.)
  # Real events from the relay/Lark stream carry event_type
  # "im.message.receive_v1"; older code paths and tests use "message" or "".
  text_msgs: list[IncomingMessage] = []
  other_msgs: list[IncomingMessage] = []
  for msg in pending:
    if (_is_user_message_event(msg) and msg.text.strip() and not msg.is_command_follow_up
        and (separate is None or msg.message_id not in separate)):
      text_msgs.append(msg)
    else:
      other_msgs.append(msg)

  groups: dict[str, list[IncomingMessage]] = {}
  for msg in text_msgs:
    groups.setdefault(_merge_group(msg), []).append(msg)
  merged = _merge_text_group(groups.pop(_MERGE_GROUP_USER, []))
  # Internal injections ride as their own queue entries so each keeps the
  # is_internal flag that lets it past the human-sender check.
  for internal in groups.values():
    extra = _merge_text_group(internal)
    if extra is not None:
      other_msgs.insert(0, extra)

  # Return merged text + any messages that need separate handling
  if other_msgs:
    # Non-text messages (card actions, commands) stay individual
    return merged, other_msgs
  return merged


def _requeue_pending(
  pending: list[IncomingMessage],
  channel: LarkChannel,
  *,
  separate: set[str] | None = None,
) -> None:
  """Merge pending messages and push back into the channel queue."""
  if not pending:
    return
  result = _merge_pending(pending, separate=separate)
  if result is None:
    return
  # _merge_pending returns a tuple when there are non-text messages
  if isinstance(result, tuple):
    merged, others = result
    if merged is not None:
      channel.push_back(merged)
    for msg in others:
      channel.push_back(msg)
  else:
    channel.push_back(result)


def _in_turn_filtered_out(
  msg: IncomingMessage,
  bot_open_id: str,
  is_own_message: Callable[[str], bool],
) -> bool:
  """Return True iff a regular in-turn message should be ignored under
  ``need_mention=True`` because it isn't bot-directed.

  Recall events and card.action.trigger events are system-level signals
  and must NOT pass through this filter — callers handle those branches
  before invoking this helper.
  """
  kept = messages.filter_bot_interactions(
    [msg], bot_open_id, is_own_message=is_own_message)
  return not kept


def _accepts_without_mention(
  msg: IncomingMessage, handled: bool, native_prompt: str | None,
) -> bool:
  """Accept recognized text commands and the prompts they explicitly enqueue."""
  return msg.msg_type in ("text", "post") and (
    handled or native_prompt is not None or msg.is_command_follow_up)


def _command_follow_up(msg: IncomingMessage, text: str) -> IncomingMessage:
  return dataclasses.replace(msg, text=text, display_text=text, is_command_follow_up=True)


def _recorded_parent_text(row: JsonObject | None) -> str | None:
  """Text to quote for a DB-recorded parent message; None if unusable.

  A quote whose stored text hit ``RECORDED_TEXT_LIMIT`` carries
  ``TRUNCATION_MARKER``. Returning None makes the channel fetch Lark's
  original card (the full answer) instead of handing the model a silently
  cut quote; a row with no text at all is equally unusable.
  """
  if not row:
    return None
  text = row.get("text")
  if not text:
    return None
  text = str(text)
  return None if is_truncated_text(text) else text


async def _send_diff(
  channel: LarkChannel, chat_id: str, directory: str, source: str, anchor: str = "",
) -> None:
  try:
    patch, status = await git_diff.read_diff(directory)
    await channel.send_diff(chat_id, patch, status, source_message_id=source,
                            thread_anchor=anchor)
  except Exception:
    log.exception("Diff delivery failed for %s", chat_id)


async def _dispatch_diff(
  channel: LarkChannel, chat_id: str, directory: str, source: str,
  *, background: set[asyncio.Task[None]] | None = None,
) -> None:
  delivery = _send_diff(channel, chat_id, directory, source)
  if background is None:
    await delivery
    return
  # The signal watcher is cancelled at turn end. Keep delivery independent.
  task = asyncio.create_task(delivery)
  background.add(task)
  task.add_done_callback(background.discard)


async def _send_response(
  channel: LarkChannel, chat_id: str, text: str, db: Database,
) -> str | None:
  text = text.strip()
  if not text:
    return None
  try:
    if _should_send_plain_text(text):
      msg_id = await channel.send_text(chat_id, text)
      log.info("Response sent transport=text chat=%s msg=%s", chat_id, msg_id)
    else:
      card = cards.build_markdown_card(text)
      msg_id = await channel.send_card(chat_id, card)
      log.info("Response sent transport=card chat=%s msg=%s", chat_id, msg_id)
    db.record_sent(msg_id, text=text, chat_id=chat_id)
    _register_msg(msg_id, chat_id)
    return msg_id
  except Exception as e:
    log.error("Send error: %s", e)
    return None


async def _send_forks_listing(
  channel: LarkChannel, chat_id: str, fork_mgr: ForkManager, db: Database,
) -> str | None:
  """`/forks` — the branch listing as a card, WITH one button per entry.

  A separate path from :func:`_send_response` because that one builds a
  button-less markdown card, and the buttons are the way IN: a chat applink is
  a silent no-op from the chat that renders it, so a listing of links is
  readable but untappable. The DB records the BODY, not the card — quoting the
  card must not replay the buttons.
  """
  infos = fork_mgr.listing()
  card = build_listing_card(infos, chat_id=chat_id)
  text = fork_listing_markdown(infos)
  try:
    msg_id = await channel.send_card(chat_id, card)
  except Exception as e:
    log.error("Send error: %s", e)
    return None
  log.info("Response sent transport=forks-card chat=%s msg=%s entries=%d",
           chat_id, msg_id, len(infos))
  db.record_sent(msg_id, text=text, chat_id=chat_id)
  _register_msg(msg_id, chat_id)
  return msg_id


def _register_msg(msg_id: str, chat_id: str) -> None:
  """Register message for reaction routing (relay only, best-effort)."""
  from .config import load_relay_config
  relay_url, _ = load_relay_config()
  if relay_url and msg_id:
    from . import relay as relay_client
    relay_client.register_message(msg_id, chat_id)


# Ceiling on consecutive notification-triggered turns. A background
# notification starts a real turn, and that turn's own tool use can start
# another background task — which notifies again. Two instant-firing Monitors
# (``tail -F`` matching a line already in the log) would otherwise ping-pong
# with no human in the loop. Any real user message resets the count.
MAX_IDLE_AUTO_TURNS = 3

# Ended Monitors keep their card in the registry so the model's wrap-up answer
# (which arrives tagged with the dead task id) lands on that card instead of a
# stray 🔔 one. They are pruned oldest-first past this many, so a long-lived
# chat that arms watch after watch cannot grow the registry without bound.
MAX_ENDED_MONITOR_CARDS = 8

# Header title + colour per SDK task status. The old notifier hardcoded
# "✅ 后台任务完成" for every status, so a `stopped` / `failed` task read as a
# success. Status is `completed` | `failed` | `stopped` in the SDK.
_IDLE_STATUS_STYLES = {
  "completed": ("✅ 后台任务完成", "green"),
  "failed": ("❌ 后台任务失败", "red"),
  "stopped": ("⏹ 后台任务已停止", "grey"),
}
_IDLE_STATUS_FALLBACK = ("🔔 后台任务通知", "blue")

_IDLE_PROMPT_PREFIX = "[后台任务通知]"


@dataclasses.dataclass
class IdleTurnBudget:
  """Counts consecutive turns started by idle notifications.

  Daemon-scoped rather than turn-scoped, and handed to ``_idle_notifier_for``
  so the count survives the adapter rebuild on ``/agent``. Owned by the main
  loop: only ``_handle_idle_event`` bumps it and only the main loop resets it,
  so it never needs a lock.
  """
  consecutive: int = 0
  max_consecutive: int = MAX_IDLE_AUTO_TURNS


class MonitorCard:
  """The card a live Monitor owns — one card, rolled over when full.

  The "👀" marker that announced the watch IS the card its reports append to,
  so a 15-minute watch leaves one legible card instead of a trail of them. The
  title is fixed at arming time (the model's own ``description``, which is
  what makes it meaningful) and the footer carries the meta — cadence, task,
  how many reports are in there.

  When a report no longer fits, nothing is thrown away: the current card is
  frozen with "续卡见下一张" exactly like a rolled-over Working card, and the
  report opens the next part.
  """
  def __init__(
    self, message_id: str, title: str, meta: str, sections: list[str],
    part: int = 1, updates: int = 0, ended: str = "",
  ) -> None:
    self.message_id = message_id
    self.title = title
    self.meta = meta          # cadence / timeout, fixed at arming time
    self.sections = sections  # one markdown block per entry
    self.part = part
    self.updates = updates
    # Set once the watch is over ("⏹ 已停止" / "✅ 已结束" / "❌ 失败退出").
    # A dead watch's card otherwise looks exactly like a live one — and a
    # model that stops a broken watch and re-arms it with the same
    # description leaves the chat with two indistinguishable 👀 cards
    # (2026-10-29, oc_956058b1…).
    self.ended = ended

  def clone(self) -> MonitorCard:
    return MonitorCard(
      self.message_id, self.title, self.meta, list(self.sections),
      self.part, self.updates, self.ended)

  def finished(self, status: str) -> MonitorCard:
    """This card's watch ended — a final, frozen version carrying the reason."""
    clone = self.clone()
    clone.ended = _MONITOR_END_LABELS.get(status, "已结束")
    return clone

  def with_report(self, text: str) -> MonitorCard:
    clone = self.clone()
    clone.sections.append(text)
    clone.updates += 1
    return clone

  def continued(self, text: str) -> MonitorCard:
    """The next part: a fresh card opened by ``text``."""
    return MonitorCard(
      "", self.title, self.meta, [text], self.part + 1, self.updates + 1)

  def adopt(self, other: MonitorCard) -> None:
    """Take over ``other``'s state once its card is actually on the wire."""
    self.message_id = other.message_id
    self.title = other.title
    self.meta = other.meta
    self.sections = other.sections
    self.part = other.part
    self.updates = other.updates
    self.ended = other.ended

  def title_text(self) -> str:
    if self.part == 1:
      return self.title
    return f"{self.title} · 续 {self.part}"

  def footer(self, continued_away: bool = False) -> str:
    parts = [self.meta]
    if self.updates:
      parts.append(f"已汇报 {self.updates} 次")
    elif not self.ended:
      parts.append("已挂上，有结果会自动汇报")
    if self.ended:
      parts.append(self.ended)
    if continued_away:
      parts.append("续卡见下一张")
    return " · ".join(p for p in parts if p)


_MONITOR_END_LABELS = {
  "stopped": "⏹ 已停止",
  "failed": "❌ 失败退出",
  "completed": "✅ 已结束",
  "timeout": "⏱ 已超时",
}


def _monitor_card(
  entry: MonitorCard, continued_away: bool = False,
) -> JsonObject:
  return cards.build_sections_card(
    entry.sections, title=entry.title_text(),
    color="grey" if entry.ended else "blue",
    note=entry.footer(continued_away))


class MonitorCards:
  """task_id → the card that Monitor owns. Daemon-scoped, main-loop owned.

  Keyed by task identity, NOT by "is this the previous message": a monitor
  fires minutes apart and anything may land in between (a real turn, another
  watch, a command reply), yet its next report still belongs on its own card.

  A finished watch KEEPS its entry, marked ``ended``, instead of being dropped:
  ending a watch makes the CLI run one last turn for the model to wrap up, and
  that answer arrives tagged with the (now dead) task id. Dropping the entry
  sent it down the fallback path — a stray 🔔 card — and worse, re-registered a
  dead watch, so ``sole_live_task_id()`` saw two entries and could no longer
  attribute the next real fire either (2026-10-29, oc_956058b1…: 4 good
  appends, then a stop, then every later report became a bell card).
  ``sole_live_task_id()`` therefore counts only the un-ended entries, and the
  ended ones are pruned oldest-first past ``MAX_ENDED_MONITOR_CARDS``.
  """
  def __init__(self) -> None:
    self._by_task: dict[str, MonitorCard] = {}
    self._ended_order: list[str] = []
    # Every task id seen ending in this process, card or not. A watch armed by
    # a PREVIOUS daemon has no entry here, but its notification is fully
    # delivered and its CLI-side wrap-up turn still arrives afterwards — the
    # registry has to remember the ending anyway, or that answer posts a 🔔
    # card and re-registers a dead watch as live (2026-10-29, oc_956058b1…).
    self._ended_seen: list[str] = []

  def mark_ended(self, task_id: str, status: str) -> MonitorCard | None:
    """Freeze the entry in place; None when this task owns no card."""
    if not task_id:
      return None
    if task_id not in self._ended_seen:
      self._ended_seen.append(task_id)
      del self._ended_seen[:-MAX_ENDED_MONITOR_CARDS]
    entry = self._by_task.get(task_id)
    if entry is None:
      return None
    ended = entry.finished(status)
    entry.adopt(ended)
    if task_id not in self._ended_order:
      self._ended_order.append(task_id)
    self._prune_ended()
    return entry

  def _prune_ended(self) -> None:
    while len(self._ended_order) > MAX_ENDED_MONITOR_CARDS:
      self._by_task.pop(self._ended_order.pop(0), None)

  def register(
    self, task_id: str, message_id: str, title: str, meta: str,
    sections: list[str], updates: int = 0,
  ) -> None:
    if not task_id or not message_id:
      return
    # A dead task must never come back as a live watch: registering it would
    # win the sole-live attribution it does not deserve and swallow the next
    # real fire's task id.
    if self.is_ended(task_id):
      return
    self._by_task[task_id] = MonitorCard(
      message_id, title, meta, sections, updates=updates)

  def is_ended(self, task_id: str) -> bool:
    """True when this task has reported its ending in this process."""
    return bool(task_id) and task_id in self._ended_seen

  def get(self, task_id: str) -> MonitorCard | None:
    return self._by_task.get(task_id) if task_id else None

  def sole_live_task_id(self) -> str:
    """The only live watch's id, or "" when there is none or several.

    A Monitor fire reaches Nemo as a plain spontaneous turn — the CLI injects
    the event into the model's context but the SDK stream carries no task id
    (no TaskNotificationMessage, and the injected user message is not echoed
    back; verified from a live run 2026-10-29). With exactly one watch live
    the report can only belong to it, which is what keeps a single Monitor on
    one card. Ambiguous with several armed, so don't guess there.
    """
    live = [tid for tid, entry in self._by_task.items() if not entry.ended]
    if len(live) == 1:
      return live[0]
    return ""

  def forget(self, task_id: str) -> None:
    self._by_task.pop(task_id, None)
    if task_id in self._ended_order:
      self._ended_order.remove(task_id)

  def clear(self) -> None:
    self._by_task.clear()
    self._ended_order.clear()
    self._ended_seen.clear()


def _idle_status_style(status: str) -> tuple[str, str]:
  """Map an SDK task status to a (title, header colour) pair."""
  return _IDLE_STATUS_STYLES.get(status, _IDLE_STATUS_FALLBACK)


def _idle_prompt_message(
  chat_id: str, event: BackgroundTaskDoneEvent,
) -> IncomingMessage:
  """Build the internal message that turns a task notification into a turn.

  A notification the CLI surfaces *between* turns has nobody to act on it —
  the host's notifier can only display it, which is why a completion used to
  dead-end in a card with no follow-up. Re-queuing it through the channel
  makes the main loop run an ordinary turn, so the result is either acted on
  or explicitly dismissed.
  """
  now = time.time()
  lines = [
    f"{_IDLE_PROMPT_PREFIX} 任务 `{event.task_id}` "
    f"状态：{event.status or 'unknown'}。",
  ]
  if event.summary:
    lines += ["", event.summary]
  if event.output_file:
    lines += ["", f"输出文件：{event.output_file}"]
  lines += [
    "",
    "这是 Nemo 自动转达的通知：上面这个后台任务在你上一个回合结束后才报出",
    "结果，当时你没能看到它。请自行判断是否需要跟进——",
    "- 有结果要汇报、或有后续动作要做，就直接做，然后给用户一段简短的更新；",
    "- 如果无事可做（例如上一个回合已经汇报过），只回一句极简说明，"
    "不要重复已经做过的工作。",
    "不要复述这条通知本身。",
  ]
  return IncomingMessage(
    event_type="im.message.receive_v1",
    chat_id=chat_id,
    sender_id="",  # synthetic — not from a real user
    message_id=f"idle_{event.task_id[:12]}_{int(now)}",
    msg_type="text",
    text="\n".join(lines),
    create_time=str(int(now * 1000)),
    is_internal=True,
  )


def _watch_done_message(chat_id: str, watch: Watch) -> IncomingMessage:
  """The one turn a finished daemon-owned watch gets.

  The watch streams its own reports to the card, so the model is woken
  ONCE — when the process is gone. Either it has something the user needs to
  hear, or it says nothing new; both need a turn, and neither needs the
  report stream (2026-11-06: routing the reports themselves through turns is
  what made their identity depend on CLI bookkeeping).
  """
  now = time.time()
  return IncomingMessage(
    event_type="im.message.receive_v1",
    chat_id=chat_id,
    sender_id="",  # synthetic — not from a real user
    message_id=f"watch_{watch.watch_id}_{int(now)}",
    msg_type="text",
    text=watch_done_prompt(watch),
    create_time=str(int(now * 1000)),
    is_internal=True,
  )


def _idle_budget_card(
  event: BackgroundTaskDoneEvent, budget: IdleTurnBudget,
) -> JsonObject:
  """Fallback card for once the auto-turn budget is spent.

  Keeps the pre-existing "tell the user the task finished" behaviour, but
  says why nothing followed it — the unexplained silence was the confusing
  part.
  """
  title, color = _idle_status_style(event.status)
  lines = [f"任务 `{event.task_id[:12]}`"]
  if event.status:
    lines.append(f"状态：`{event.status}`")
  if event.summary:
    lines += ["", _truncate_for_preview(event.summary)]
  lines += [
    "",
    f"<font color='grey'>已连续自动跟进 {budget.max_consecutive} 次，"
    "暂停自动响应；你发下一条消息后恢复。</font>",
  ]
  return cards.build_markdown_card("\n".join(lines), title=title, color=color)


_IDLE_ERROR_TITLE = "❌ 后台报告无法归属"


async def _send_idle_error_card(
  channel: LarkChannel, chat_id: str, headline: str, detail: str,
  *, thread_anchor: str = "",
) -> None:
  """Surface an undeliverable idle report as a RED card.

  A ``log.error`` alone is invisible to the chat, and the chat is where
  someone actually sees the problem. This card reports a FAULT — it is not a
  home for the report and it never registers as a Monitor: the report itself
  is still dropped. ``thread_anchor`` posts it into a /fork branch's thread
  instead of the main chat, like every other card of that watch.
  """
  card = cards.build_card(
    _IDLE_ERROR_TITLE, body=f"**{headline}**\n\n{detail}", color="red")
  try:
    if thread_anchor:
      msg_id, _ = await channel.send_card_in_thread(thread_anchor, card)
    else:
      msg_id = await channel.send_card(chat_id, card)
  except Exception as exc:
    log.error("Idle error card send FAILED too: %s", exc)
    return
  _register_msg(msg_id, chat_id)
  log.info("Idle error card sent chat=%s msg=%s thread_anchor=%s",
           chat_id, msg_id, thread_anchor or "-")


async def _announce_monitor_started(
  channel: LarkChannel, chat_id: str, monitors: MonitorCards,
  announced: set[str], record_monitor: Callable[[str, str], None],
  record_sent: Callable[[str, str], None], event: TaskStartedEvent,
) -> None:
  """Post a marker card the instant a background task is armed.

  A Monitor that only speaks on its terminal sentinel is invisible until it
  fires: the user asked for a watch, was told 盯着了, and then heard nothing
  for 31 minutes while the watched job ran normally (2026-10-29). From the
  chat there was no way to tell whether anything had been armed at all.
  Announcing the arming itself makes that observable at the moment it
  happens.

  ONLY the Monitor tool is announced. ``task_type`` is not enough to tell a
  watch from ordinary work: the CLI reports a Monitor AND any Bash call it
  promotes to a task as ``local_bash``, so keying off it put "后台监控已挂上"
  on plain ``git merge`` / ``go build`` commands (2026-10-29: a group was
  told a monitor was armed when the model was just running a foreground
  command). The spawning tool name comes from the tool_use block via
  ``tool_use_id``; when it is unknown we stay silent rather than claim a
  watch that may not exist.

  TWO callers, and they need different threading: a turn's event handler
  runs on the SDK thread and blocks on the send, while the idle drainer's
  announce runs on the main loop and must only SCHEDULE this coroutine —
  awaiting it there deadlocks the loop that has to perform the send
  (2026-10-30, oc_956058b1…).
  """
  log.info("Background task started: task=%s type=%s tool=%s desc=%r",
           event.task_id, event.task_type or "?",
           event.tool_name or "?", event.description[:120])
  if event.tool_name != "Monitor":
    return
  if event.task_id:
    # Persist the live watch: a Monitor dies with the daemon and nothing in
    # the chat says so, so the next process needs this list to tell the
    # model the truth on its first turn.
    try:
      record_monitor(event.task_id, event.description.strip())
    except Exception as e:
      log.warning("Failed to record monitor %s: %s", event.task_id, e)
  if event.task_id and event.task_id in announced:
    return
  if event.task_id:
    announced.add(event.task_id)
  try:
    await _post_monitor_marker(
      channel, chat_id, monitors, label="task", item_id=event.task_id,
      description=event.description, command=event.command,
      timeout_ms=event.timeout_ms, record_sent=record_sent)
    log.info("Background-task marker card sent: task=%s", event.task_id)
  except Exception as e:
    # Never fail a turn over a cosmetic card.
    log.warning("Background-task marker card failed (task=%s): %s",
                event.task_id, e)


async def _post_monitor_marker(
  channel: LarkChannel, chat_id: str, monitors: MonitorCards, *,
  label: str, item_id: str, description: str, command: str,
  timeout_ms: int, record_sent: Callable[[str, str], None],
  thread_anchor: str = "",
) -> None:
  """Send the 👀 card a watch's reports append to, and register it.

  This marker IS the watch's card: every report appends to it, so the chat
  keeps one live card per watch instead of a stream of cards. ``label`` is
  the id's kind in the grey header — "watch" for a daemon-owned process,
  "task" for the legacy CLI-owned path. A /fork branch's watch passes its
  thread's root msg id as ``thread_anchor`` so the card lands in the branch's
  thread, never the main chat.
  """
  body = description.strip() or "后台监控"
  # Say how often it actually looks. The Monitor tool has no interval field,
  # so the cadence comes from the command's own sleep; without it "已挂上"
  # still left the user guessing when a result might appear.
  note = cards.monitor_cadence(command, timeout_ms)
  # The description is the model's own words for this watch, so it makes a
  # meaningful title — and it stays fixed for the card's life, which is what
  # makes one scrolling card legible.
  card_title = f"👀 {body}"
  first = f"<font color='grey'>{label} {item_id}</font>"
  card = cards.build_sections_card(
    [first], title=card_title, color="blue", note=note)
  if thread_anchor:
    msg_id, _ = await channel.send_card_in_thread(thread_anchor, card)
  else:
    msg_id = await channel.send_card(chat_id, card)
  _register_msg(msg_id, chat_id)
  record_sent(msg_id, card_title)
  monitors.register(item_id, msg_id, card_title, note, [first])
  log.info("Monitor marker card sent: %s (%s=%s) thread_anchor=%s",
           msg_id, label, item_id, thread_anchor or "-")


async def _deliver_idle_card(
  channel: LarkChannel, chat_id: str, monitors: MonitorCards,
  task_id: str, text: str, *, thread_anchor: str = "",
) -> None:
  """Append ``text`` to the card its Monitor owns.

  There is deliberately NO generic fallback card. A report that cannot find
  its watch's card means the card registry and the SDK disagree, and papering
  that over with a "🔔 后台自动响应" card is what let the disagreement go
  unnoticed all afternoon — the card looked like a feature while the watch it
  came from was mis-attributed to a dead task (2026-10-29, oc_956058b1…).
  Such a report is dropped and surfaced as a RED error card, because a fault
  has to be visible in the chat, not only in the log.

  ``thread_anchor`` is set for a /fork branch's watch: updates PATCH the same
  message id (threaded replies are ordinary messages), and any new card a
  rollover / error opens is posted back into the branch's thread.
  """
  if not task_id:
    # No task identity on the event: attribute it to the only live watch, if
    # there is exactly one (see MonitorCards.sole_live_task_id).
    task_id = monitors.sole_live_task_id()
  entry = monitors.get(task_id)
  if entry is None:
    if monitors.is_ended(task_id):
      # The watch already reported its ending and owns no card here (it was
      # armed by a previous daemon, or the ending was delivered as a turn).
      # Its wrap-up adds nothing the chat does not already know.
      log.info(
        "Idle report for an already ended task, no card to append chat=%s "
        "task=%s", chat_id, task_id[:12])
    else:
      label = task_id[:12] or "未归属"
      log.error(
        "Monitor report has no card to land on — dropped. chat=%s "
        "task=%s. The card registry does not know this watch; a report only "
        "reaches its own card now, so this means the card was never "
        "registered or it was cleared while the watch kept running.",
        chat_id, label)
      await _send_idle_error_card(
        channel, chat_id,
        f"监控 `{label}` 的报告找不到对应的卡片，已丢弃。",
        "这通常意味着卡片注册失败，或卡片登记在监控仍在运行时被清掉了。"
        "\n\n报告内容：\n\n"
        f"{_truncate_for_preview(text, 600)}",
        thread_anchor=thread_anchor)
    return

  # Mutate only after the PATCH succeeds, so a failed edit never desyncs
  # the card from what Lark actually shows.
  staged = entry.with_report(text)
  if not cards.card_exceeds_rollover(
      _monitor_card(staged), TURN_CARD_ROLLOVER_BYTE_LIMIT):
    try:
      await channel.update_card(entry.message_id, _monitor_card(staged))
    except Exception as exc:
      log.error(
        "Monitor card append FAILED, report dropped (msg=%s task=%s): %s",
        entry.message_id, task_id[:12], exc)
      await _send_idle_error_card(
        channel, chat_id,
        f"监控 `{task_id[:12]}` 的报告写入卡片失败，已丢弃。",
        f"卡片 `{entry.message_id}` 更新失败：{exc}\n\n报告内容：\n\n"
        f"{_truncate_for_preview(text, 600)}",
        thread_anchor=thread_anchor)
      return
    entry.adopt(staged)
    log.info(
      "Monitor card appended chat=%s task=%s msg=%s (%d reports, part %d)",
      chat_id, task_id[:12], entry.message_id, entry.updates, entry.part)
    return

  # Full: freeze this card exactly like a rolled-over Working card and open
  # the next part with the new report. Nothing is ever discarded.
  try:
    await channel.update_card(
      entry.message_id, _monitor_card(entry, continued_away=True))
  except Exception as exc:
    log.error("Monitor card rollover edit FAILED (msg=%s): %s",
              entry.message_id, exc)
    await _send_idle_error_card(
      channel, chat_id,
      f"监控 `{task_id[:12]}` 的卡片封存失败。",
      f"卡片 `{entry.message_id}` 更新失败：{exc}",
      thread_anchor=thread_anchor)
  staged = entry.continued(text)
  try:
    if thread_anchor:
      msg_id, _ = await channel.send_card_in_thread(
        thread_anchor, _monitor_card(staged))
    else:
      msg_id = await channel.send_card(chat_id, _monitor_card(staged))
  except Exception as exc:
    log.error("Monitor card rollover send FAILED (task=%s): %s",
              task_id[:12], exc)
    await _send_idle_error_card(
      channel, chat_id,
      f"监控 `{task_id[:12]}` 的续卡发送失败，报告已丢弃。",
      f"{exc}\n\n报告内容：\n\n{_truncate_for_preview(text, 600)}",
      thread_anchor=thread_anchor)
    return
  _register_msg(msg_id, chat_id)
  staged.message_id = msg_id
  entry.adopt(staged)
  log.info(
    "Monitor card rolled over chat=%s task=%s msg=%s (part %d)",
    chat_id, task_id[:12], msg_id, entry.part)


async def _close_monitor_card(
  channel: LarkChannel, monitors: MonitorCards, task_id: str, status: str,
) -> None:
  """Freeze the watch's card with its end label and retire it from the registry.

  A Monitor ends in one of two places, and BOTH need this: a watch stopped or
  finishing inside a turn comes through ``TaskDoneEvent``, while one that ends
  between turns only surfaces as ``BackgroundTaskDoneEvent`` from the idle
  drainer — which used to just forget the card, leaving a dead watch looking
  exactly like a live one (2026-10-29, oc_956058b1…: the model stopped a
  broken watch and re-armed it under the same description, so the chat held
  two identical 👀 cards).
  """
  entry = monitors.mark_ended(task_id, status)
  if entry is None:
    return
  try:
    await channel.update_card(entry.message_id, _monitor_card(entry))
    log.info("Monitor card closed msg=%s task=%s status=%s",
             entry.message_id, task_id[:12], status or "?")
  except Exception as exc:
    # Never fail a turn over a cosmetic card.
    log.warning("Monitor card close failed (task=%s): %s", task_id, exc)


# The idle-drainer events the host reacts to. TaskStarted belongs here because
# the CLI runs some turns ITSELF (the wrap-up after a notification), and a
# Monitor the model arms in one of those reaches the host only this way —
# dropping it left the watch with no marker card and made every fire it
# produced unattributable (2026-10-30, oc_956058b1…). Named so the control
# test can patch it out and prove the branch is what carries the arming.
_IDLE_SURFACED_EVENTS = (
  TaskStartedEvent, BackgroundTaskDoneEvent, BackgroundTurnDoneEvent)


def _idle_notifier_for(
  channel: LarkChannel,
  chat_id: str,
  budget: IdleTurnBudget,
  pending: set[asyncio.Task[None]],
  loop: asyncio.AbstractEventLoop,
  monitors: MonitorCards,
  clear_monitor: Callable[[str], None],
  announce_started: Callable[[TaskStartedEvent], None],
) -> Callable[[object], None]:
  """Build the idle-event notifier handed to ``CodingAgent.set_idle_notifier``.

  Invoked from the SDK thread when the backend surfaces a spontaneous event
  between turns (a background task completing, a Monitor firing). The event is
  hopped onto the main loop — which owns ``budget`` and the channel queue —
  and then becomes either a real turn (``BackgroundTaskDoneEvent``) or a
  notification card (``BackgroundTurnDoneEvent``: the CLI already ran that
  turn itself, so re-prompting would only duplicate its text).

  The return value is intentionally sync and side-effect only, matching the
  on_event threading contract.
  """
  def _notify(event: object) -> None:
    if not isinstance(event, _IDLE_SURFACED_EVENTS):
      return
    try:
      loop.call_soon_threadsafe(_handle_idle_event, event)
    except RuntimeError as exc:
      # Main loop already closed (shutdown) — the drainer outlives it briefly.
      log.warning("Idle notification dropped, main loop gone: %s", exc)

  def _track(task: asyncio.Task[None]) -> None:
    """Hold a strong ref so a scheduled send isn't GC'd mid-flight."""
    pending.add(task)
    task.add_done_callback(pending.discard)

  def _send(card: JsonObject) -> None:
    async def _post() -> None:
      try:
        msg_id = await channel.send_card(chat_id, card)
      except Exception as exc:
        log.warning("Idle notification send failed: %s", exc)
        return
      log.info("Idle notification sent chat=%s msg=%s", chat_id, msg_id)
      _register_msg(msg_id, chat_id)
    _track(asyncio.ensure_future(_post()))

  def _handle_idle_event(event: object) -> None:
    """Runs on the main loop — the only place ``budget`` is touched."""
    if isinstance(event, TaskStartedEvent):
      # A Monitor armed by a turn the CLI ran on its own (the wrap-up after a
      # notification, say) reaches us only through the drainer. Its marker
      # card IS the card its reports append to, so skipping it left the watch
      # owning nothing: every fire became a red "无法归属" card
      # (2026-10-30, oc_956058b1…). ``announce_started`` schedules rather
      # than blocks — we are ON the loop that performs the send.
      announce_started(event)
      return
    if isinstance(event, BackgroundTaskDoneEvent):
      # A Monitor that finished between turns is no longer live; clear the
      # persisted record so a restart doesn't announce a watch that already
      # ended. (``db`` is a main_loop local and this function is module-level,
      # so the write comes in as a callable — reading it off a global raised
      # NameError on every idle completion, silently losing the cleanup.)
      try:
        clear_monitor(event.task_id)
      except Exception as e:
        log.warning("Failed to clear monitor %s: %s", event.task_id, e)
      # Its card is final now: close it out (a dead watch's card that merely
      # stops changing is indistinguishable from a live one) and retire it.
      _track(asyncio.ensure_future(_close_monitor_card(
        channel, monitors, event.task_id, event.status)))
      if budget.consecutive >= budget.max_consecutive:
        log.info(
          "Idle notification: auto-turn budget spent (%d), card instead "
          "chat=%s task=%s", budget.max_consecutive, chat_id,
          event.task_id[:12])
        _send(_idle_budget_card(event, budget))
        return
      budget.consecutive += 1
      channel.push_back(_idle_prompt_message(chat_id, event))
      log.info(
        "Idle notification queued as turn chat=%s task=%s status=%s (%d/%d)",
        chat_id, event.task_id[:12], event.status,
        budget.consecutive, budget.max_consecutive)
      return
    _track(asyncio.ensure_future(_deliver_idle_card(
      channel, chat_id, monitors, event.task_id,
      _truncate_for_preview(event.text))))

  return _notify


def _truncate_for_preview(text: str, limit: int = 2000) -> str:
  """Return text clipped to ``limit`` chars at a line boundary."""
  if len(text) <= limit:
    return text
  return text[:limit].rsplit("\n", 1)[0] + "\n\n_…truncated_"


def _cancel_emoji(elapsed: float) -> str:
  """Pick an emoji based on how long the turn ran before cancellation."""
  if elapsed < 3:
    return "👋"
  if elapsed < 30:
    return "🛑"
  if elapsed < 120:
    return "😮‍💨"
  if elapsed < 300:
    return "💨"
  return "🫠"


def _attach_timeline_file(
  channel: LarkChannel, chat_id: str, thinking,
) -> None:
  """Upload the full (uncapped) thinking timeline as a .md file.

  Called when the inline card panel is trimmed (cards.TIMELINE_CHAR_BUDGET) so
  a very long turn's complete timeline is preserved despite the bounded card.
  Best-effort: a failed attach must never block the done card.
  """
  try:
    import tempfile
    text = cards.render_timeline_markdown(thinking)
    file_dir = os.path.join("/tmp/nemo", "nemo-files")
    os.makedirs(file_dir, exist_ok=True)
    fd, path = tempfile.mkstemp(
      suffix=".md", prefix="nemo-timeline-", dir=file_dir)
    with os.fdopen(fd, "w") as f:
      f.write(text)
    from .lark import api as lark_api
    file_key = lark_api.upload_file(channel.token, path)
    lark_api.send_file(channel.token, chat_id, file_key)
    log.info(
      "Attached full timeline as file (%d steps): %s",
      len(thinking), path)
  except Exception as e:
    log.warning("Failed to attach timeline file: %s", e)


_done_body_segments = turn_cards.done_body_segments


def _upload_body_as_file(
  *,
  channel: LarkChannel,
  chat_id: str,
  turn_card: CardRef,
  final_text: str,
  build_card,
  patch,
  send_text_fallback: Callable[[str], object] | None = None,
) -> CardRef:
  """Upload `final_text` as a .md file and patch the card with a short preview.

  Used as the terminal fallback when the body itself is too large to render
  inline. Returns the resulting card handle. This is the LAST card attempt,
  so if it fails there is nothing left to render the answer into — the text
  fallback posts it plainly rather than losing it.
  """
  try:
    import tempfile
    file_dir = os.path.join("/tmp/nemo", "nemo-files")
    os.makedirs(file_dir, exist_ok=True)
    fd, overflow_path = tempfile.mkstemp(
      suffix=".md", prefix="nemo-response-", dir=file_dir)
    with os.fdopen(fd, "w") as f:
      f.write(final_text)
    from .lark import api as lark_api
    file_key = lark_api.upload_file(channel.token, overflow_path)
    lark_api.send_file(channel.token, chat_id, file_key)
    log.info("Sent overflow response as file: %s", overflow_path)
    preview = final_text[:500].rsplit("\n", 1)[0]
    preview += f"\n\n_…full response ({len(final_text)} chars) sent as file_"
    turn_card = patch(build_card(preview))
  except Exception as e:
    log.warning("Failed to send overflow fallback: %s", e)
    if final_text and send_text_fallback is not None:
      try:
        send_text_fallback(final_text)
        log.warning("Done card and file fallback both failed (%s) — "
                    "answer sent as text", e)
      except Exception as text_err:
        log.error("Text fallback for the Done card failed too: %s", text_err)
  return turn_card


def _build_working_card(
  channel: Channel, chat_id: str, *, elapsed: int = 0, **kwargs: object,
) -> JsonObject:
  """Build the working-phase card (the CardKit entity card).

  A thin wrapper over ``cards.build_working_card`` so a /fork branch and the
  main turn name the same builder. ``chat_id`` is baked into the Stop /
  AskUserQuestion buttons'
  ``value.chat_id``, and dropping it left every main-turn button routing on
  a fallback the relay only sometimes provides.
  """
  del channel
  return cards.build_working_card(chat_id=chat_id, elapsed=elapsed, **kwargs)


def _prompt_summary(message: IncomingMessage, bot_open_id: str) -> str:
  if message.is_internal:
    return ""
  text = message.display_text if message.display_text is not None else message.text
  visible = messages.strip_mentions_preserve_newlines(text, [message], bot_open_id=bot_open_id)
  return cards.turn_summary(messages.strip_parent_quote(visible))


def _update_done_card_with_fallback(
  *,
  channel: LarkChannel,
  chat_id: str,
  turn_card: CardRef,
  final_text: str,
  thinking,
  elapsed: int,
  has_tool_calls: bool | None = None,
  body_segments: list[str] | None = None,
  usage,
  await_channel,
  register_msg,
  compact_notice: str = "",
  answered_questions=None,
  send_text_fallback: Callable[[str], object] | None = None,
) -> CardRef:
  """Update the done card with tiered fallback; return the resulting handle.

  The inline timeline is bounded (cards.TIMELINE_CHAR_BUDGET); when it was
  trimmed, the full timeline is attached as a .md file so no detail is lost.

  Card-size handling:
  - Lark accepts an oversized card with code=0 but renders an EMPTY body (no
    exception), so we check size proactively rather than wait for a failure.
  - An oversized card now can only come from a huge final_text (the timeline
    is bounded) — that goes straight to the body-as-file fallback.
  - A transport blip (exception) still retries with a truncated preview, then
    the file fallback, as before.
  - If the card cannot be written at all, there is no second card transport
    to fall back to — but the ANSWER must not be lost, so it is posted as
    plain text (``send_text_fallback``). A cardless turn is the only
    degradation left.
  """
  # Preserve the full timeline as a file when the inline panel was trimmed.
  if cards.timeline_overflows(thinking):
    _attach_timeline_file(channel, chat_id, thinking)

  def _build(body: str, segments: list[str] | None = None) -> JsonObject:
    return cards.build_turn_card(
      "done", body=body, body_segments=segments, steps=thinking,
      elapsed=elapsed, has_tool_calls=has_tool_calls,
      usage=usage,
      compact_notice=compact_notice,
      answered_questions=answered_questions,
    )

  def _patch(card: JsonObject) -> CardRef:
    nonlocal turn_card
    prev_id = turn_card.message_id
    # A FINAL update: it must never be dropped (force=True), and the channel
    # may replace the card, so the effective handle is what we keep.
    turn_card = await_channel(
      channel.update_turn_card(turn_card, card, force=True))
    if turn_card.message_id != prev_id:
      register_msg(turn_card.message_id, chat_id)
    return turn_card

  # The file/preview fallbacks have one body string, so flatten the segments
  # the same way they read inline.
  combined = "\n\n---\n\n".join(body_segments) if body_segments else final_text

  full_card = _build(final_text, body_segments)

  # Proactive size guard: an oversized card would 200 + render empty, so skip
  # the doomed PATCH and go straight to the body-as-file fallback.
  if cards.is_card_oversized(full_card):
    log.warning(
      "Done card too large (%d > %d bytes) — uploading body as file",
      cards.card_content_bytes(full_card), cards.LARK_CARD_BYTE_LIMIT)
    if not final_text:
      return turn_card
    return _upload_body_as_file(
      channel=channel, chat_id=chat_id, turn_card=turn_card,
      final_text=combined, build_card=_build, patch=_patch,
      send_text_fallback=send_text_fallback)

  try:
    return _patch(full_card)
  except Exception as e:
    log.warning("Failed to update done card: %s", e)
    first_err = e

  # Auth-class HTTP errors won't be fixed by shrinking or uploading a file.
  if (
    isinstance(first_err, urllib.error.HTTPError)
    and first_err.code in (401, 403, 404)
  ) or not final_text:
    if final_text and send_text_fallback is not None:
      try:
        send_text_fallback(final_text)
        log.warning("Done card unwritable (%s) — answer sent as text",
                    first_err)
      except Exception as text_err:
        log.error("Text fallback for the Done card failed too: %s", text_err)
    return turn_card

  preview_card = _build(_truncate_for_preview(combined))
  if not cards.is_card_oversized(preview_card):
    try:
      return _patch(preview_card)
    except Exception as e:
      log.warning("Preview card update also failed: %s", e)

  return _upload_body_as_file(
    channel=channel, chat_id=chat_id, turn_card=turn_card,
    final_text=combined, build_card=_build, patch=_patch,
    send_text_fallback=send_text_fallback)


async def _handle_turn_error(
  message: str,
  exc: Exception,
  channel: LarkChannel,
  chat_id: str,
  db: Database,
  session_id: str,
  turn_card: CardRef | None,
  steps: list,
  turn_start: float,
) -> bool:
  """Display a red error card for SDK turn errors (timeout, rate limit, etc.)."""
  log.error("Turn error: %s", exc)
  display_message = _format_turn_error_message(message)
  error_body = display_message if "\n\n" in display_message else f"**{display_message}**"
  try:
    if turn_card is not None:
      # A live answer reveal may still be armed for this card; release it so
      # a late partial PATCH cannot land on the error card (and so its state
      # does not outlive the turn).
      await channel.stop_turn_answer_stream(turn_card)
      elapsed = int(time.time() - turn_start)
      err_card = cards.build_turn_card(
        "error", body=error_body,
        steps=steps, elapsed=elapsed,
      )
      await channel.update_turn_card(turn_card, err_card, force=True)
      db.clear_working(session_id)
    else:
      err_card = cards.build_card("Error", body=error_body, color="red")
      msg_id = await channel.send_card(chat_id, err_card)
      db.record_sent(msg_id, text=display_message, chat_id=chat_id)
  except Exception as e:
    log.warning("Failed to send error card: %s", e)
    return False
  return True


async def _handle_diag(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  db: Database,
) -> None:
  """Run diagnostics and send results as a card."""
  results: list[str] = []

  # Check token
  try:
    _ = channel.token  # triggers auto-refresh if expired
    results.append("Token: OK")
  except Exception as e:
    results.append(f"Token: FAIL ({e})")

  # Check send/receive
  try:
    test_card = cards.build_card("Diag", body="test", color="grey")
    msg_id = await channel.send_card(chat_id, test_card)
    if msg_id:
      results.append("Send card: OK")
      try:
        await channel.delete_message(msg_id)
      except Exception as e:
        log.debug("Failed to delete diag test message: %s", e)
    else:
      results.append("Send card: FAIL (no msg_id)")
  except Exception as e:
    results.append(f"Send card: FAIL ({e})")

  # Check workspace tag
  try:
    from .workspace import get_workspace_id
    ws_id = get_workspace_id(project_dir)
    info = await channel.get_chat_info(chat_id)
    desc = info.get("description", "")
    tag = f"workspace:{ws_id}"
    if tag in desc:
      results.append(f"Workspace tag: OK ({ws_id})")
    else:
      results.append(f"Workspace tag: MISSING ({ws_id})")
  except Exception as e:
    results.append(f"Workspace tag: FAIL ({e})")

  body = "\n".join(f"- {r}" for r in results)
  diag_card = cards.build_card("Diagnostics", body=body, color="blue")
  try:
    await channel.send_card(chat_id, diag_card)
  except Exception as e:
    log.error("Failed to send diag card: %s", e)


async def _handle_session_list(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  db: Database,
  current_sdk_session_id: str,
) -> None:
  """Send a markdown card listing all known sessions for ``project_dir``.

  Sessions are pulled from both Claude CLI's storage (`~/.claude/...`)
  and Codex's (`~/.codex/...`) and merged into one mtime-desc list.
  Each row shows uuid prefix, agent, model, age, and a short user-
  prompt preview so the operator can identify which one to recall.
  """
  from . import sessions as _sessions
  sessions = _sessions.list_sessions(project_dir)
  if not sessions:
    await _send_response(
      channel, chat_id,
      f"No past sessions found in `{project_dir}`.",
      db,
    )
    return
  now = time.time()
  lines: list[str] = []
  for s in sessions[:30]:
    age = max(0, int(now - s.mtime))
    if age < 3600:
      when = f"{age // 60}m ago"
    elif age < 86400:
      when = f"{age // 3600}h ago"
    else:
      when = f"{age // 86400}d ago"
    marker = " ← current" if s.uuid == current_sdk_session_id else ""
    model = f" `{s.model}`" if s.model else ""
    bullets = _format_session_previews(s)
    lines.append(
      f"- `{s.uuid[:8]}` · **{s.agent}**{model} · {when}{marker}\n"
      f"{bullets}"
    )
  more = ""
  if len(sessions) > 30:
    more = f"\n\n(+{len(sessions) - 30} older sessions not shown)"
  body = (
    f"📂 `{project_dir}` — {len(sessions)} session(s)\n\n"
    + "\n".join(lines)
    + more
    + "\n\nRecall one with `/session recall <uuid prefix>`."
  )
  await _send_response(channel, chat_id, body, db)


def _format_session_message(msg, label: str) -> str:
  text = msg.text.replace("\n", " ").strip()
  if len(text) > 240:
    text = text[:237] + "..."
  return f"- **{label}** `{msg.timestamp}` · {msg.role}: {text}"


async def _handle_session_info(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  target: str,
  current_sdk_session_id: str,
  db: Database,
) -> None:
  """Send basic metadata plus first and last messages for one session."""
  from . import sessions as _sessions
  result = _sessions.session_detail(
    project_dir, target, current_uuid=current_sdk_session_id)
  if result.not_found or (not target.strip() and not current_sdk_session_id):
    if not target.strip() and not current_sdk_session_id:
      body = (
        "Current session has no SDK session id yet. "
        "If this daemon just started or no LLM turn has completed, "
        "there is no transcript to inspect."
      )
    else:
      body = (
        f"No session matches `{result.not_found}` in this project. "
        f"Run `/session list` to see what's available."
      )
    await _send_response(channel, chat_id, body, db)
    return
  if result.ambiguous:
    ambig = ", ".join(f"`{m.uuid[:8]}`" for m in result.ambiguous[:5])
    await _send_response(
      channel, chat_id,
      f"`{target}` is ambiguous — matches {ambig}. "
      f"Use more characters from the uuid.",
      db,
    )
    return
  if result.detail is None:
    await _send_response(channel, chat_id, "Session info unavailable.", db)
    return

  detail = result.detail
  s = detail.session
  import datetime as _dt
  modified = _dt.datetime.fromtimestamp(s.mtime).strftime("%Y-%m-%d %H:%M:%S")
  size_kb = max(1, detail.size_bytes // 1024) if detail.size_bytes else 0
  current = "yes" if s.uuid == current_sdk_session_id else "no"
  lines = [
    "**Session Info**",
    "",
    f"- UUID: `{s.uuid}`",
    f"- Agent: **{s.agent}**",
    f"- Model: `{s.model or 'unknown'}`",
    f"- Current: **{current}**",
    f"- Messages: **{detail.message_count}**",
    f"- Last modified: `{modified}`",
    f"- File: `{s.path}`",
    f"- Size: ~{size_kb}KB",
  ]
  if detail.message_count == 0:
    lines.extend([
      "",
      "No user/assistant messages recorded yet. "
      "This can happen for a newly-created session before the first "
      "LLM turn writes its transcript.",
    ])
  else:
    lines.extend(["", "**First Message**"])
    if detail.first_message is not None:
      lines.append(_format_session_message(detail.first_message, "first"))
    lines.extend(["", "**Last Messages**"])
    for idx, msg in enumerate(detail.last_messages, start=1):
      lines.append(_format_session_message(msg, f"last {idx}"))
  await _send_response(channel, chat_id, "\n".join(lines), db)


def _format_session_previews(s) -> str:
  """Render the per-session preview lines: first prompt + the last few.

  Deduplicates so a session with ≤4 user prompts doesn't repeat the
  first one in the "recent" bullets, and tags ages so the operator can
  tell at a glance whether a session was short or long.
  """
  def _flatten(text: str, limit: int = 80) -> str:
    return text.replace("\n", " ").strip()[:limit] or "(no user message)"
  parts: list[str] = []
  first = _flatten(s.first_user_text)
  parts.append(f"   ▸ {first}")
  recent = list(getattr(s, "last_user_texts", []) or [])
  # Drop the first prompt from the "recent" tail if it's already shown.
  if recent and recent[0].strip() == s.first_user_text.strip():
    recent = recent[1:]
  for text in recent:
    parts.append(f"   · {_flatten(text)}")
  return "\n".join(parts)


def _transcript_format_hint(agent: str) -> str:
  """The on-disk JSONL event shape for a given agent's transcript.

  Shared by the digest sub-session (``digest_transcript``) and the inline
  fallback recall prompt so both describe the file the same way.
  """
  return {
    "claude": (
      "One JSON event per line. ``type:\"user\"`` carries the user "
      "prompt at ``message.content`` (string or list of "
      "``{type:\"text\",text:...}`` blocks). ``type:\"assistant\"`` "
      "carries the model reply with ``message.model`` and the same "
      "content shape. Tool uses appear as ``tool_use`` / "
      "``tool_result`` blocks — skim them, don't quote verbatim."
    ),
    "codex": (
      "One JSON event per line. The first event is ``session_meta`` "
      "(payload.cwd, payload.model). Real turns are "
      "``type:\"response_item\"`` with ``payload.role`` of user/"
      "assistant and ``payload.content[].text`` or ``input_text``. "
      "Skip injected AGENTS.md and environment context. When a user "
      "message starts with a <system_instructions> block, skip the block "
      "and keep the prompt after </system_instructions>."
    ),
  }.get(agent, "")


async def _handle_session_recall(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  target: str,
  coding_agent: CodingAgent,
  db: Database,
  current_sdk_session_id: str = "",
) -> str:
  """Resolve ``target`` to a past session and recall it into context.

  Two paths, picked at runtime:

  - **Digest** (preferred): a throwaway, context-free read-only session
    reads the full transcript and returns a compact summary
    (``coding_agent.digest_transcript``). Only that summary — plus a
    pointer to the transcript for on-demand detail — is injected into the
    live agent's context, so recall costs the working session a few
    hundred tokens instead of a pile of raw JSONL. The summary is cached
    by session uuid (transcripts are immutable once ended), so repeat
    recalls are free.
  - **Inline fallback**: when the agent can't run a blank side session
    (Codex / OpenCode, or the digest came back empty) the live agent is
    handed the path and asked to Read it itself — the original behavior.

  When ``target`` matches no uuid it is treated as a keyword and the picker
  shows sessions with matching user or assistant messages, so
  `/session recall crash` means "which session was about the crash?".

  Returns an ERROR/usage string for the caller to send (no match,
  ambiguous, …), or "" on success (this function sends its own progress
  ack and injects the recall turn). Never touches ``_sdk_session_id`` —
  SDK resume across endpoints replays thinking-block signatures and 400s
  (see db.py).
  """
  from . import sessions as _sessions
  from .channel import IncomingMessage
  if not target.strip():
    return "Usage: `/session recall <uuid prefix>`"
  all_sessions = _sessions.list_sessions(project_dir)
  matches = _sessions.find_session(target, all_sessions)
  if not matches:
    # A keyword filters the picker by user and assistant messages.
    await _send_session_picker(
      channel, chat_id, project_dir, db, current_sdk_session_id,
      query=target.strip())
    return ""
  if len(matches) > 1:
    ambig = ", ".join(f"`{m.uuid[:8]}`" for m in matches[:5])
    return (f"`{target}` is ambiguous — matches {ambig}. "
            f"Use more characters from the uuid.")
  info = matches[0]
  try:
    size = os.path.getsize(info.path)
  except OSError:
    size = 0
  size_kb = max(1, size // 1024)
  import datetime as _dt
  when = _dt.datetime.fromtimestamp(info.mtime).strftime("%Y-%m-%d %H:%M")
  fmt_hint = _transcript_format_hint(info.agent)

  # Progress ack up front: producing the digest can take a while on a
  # large transcript (the sub-session reads it in chunks), so don't leave
  # the user staring at silence between the click/command and the recall
  # turn's placeholder card.
  await _send_response(
    channel, chat_id,
    f"📖 Recalling session `{info.uuid[:8]}` ({info.agent}, ~{size_kb}KB)…",
    db,
  )

  # Digest path: cache → blank sub-session. A "" digest (unsupported agent,
  # empty/failed run) drops us to the inline fallback below.
  summary = _sessions.read_cached_digest(info)
  if not summary:
    try:
      summary = await coding_agent.digest_transcript(info.path, fmt_hint)
    except Exception as exc:  # never let a recall digest crash the loop
      log.warning("digest_transcript raised during recall: %s", exc)
      summary = ""
    if summary:
      _sessions.write_cached_digest(info, summary)

  meta = (
    f"agent `{info.agent}`, uuid `{info.uuid[:8]}`, model "
    f"`{info.model or 'unknown'}`, last activity {when}, ~{size_kb}KB"
  )
  if summary:
    prompt = (
      _RECALL_PROMPT_PREFIX
      + "The user asked you to recall a past coding session in this "
      f"project ({meta}). A separate read-only pass already read the full "
      "transcript and produced this summary:\n\n"
      "---\n"
      f"{summary}\n"
      "---\n\n"
      f"The full transcript is at {info.path} if you need a specific "
      "detail the summary doesn't cover — Read just the relevant slice "
      "(prefer the tail), don't load it all. Hold the gist in working "
      "memory; the user may refer back to it. Reply with a short "
      "confirmation of what you recovered (lean on the summary above). "
      "Do NOT re-execute any actions described in the past session."
    )
  else:
    prompt = (
      _RECALL_PROMPT_PREFIX
      + "The user asked you to recall a past coding session in this "
      "project. Its JSONL transcript lives at:\n\n"
      f"  {info.path}\n\n"
      f"Session metadata: {meta}.\n\n"
      f"Format: {fmt_hint}\n\n"
      "Use your Read tool to skim it — for large files prefer the tail "
      "(most recent turns are usually more relevant than the opening "
      "setup). Figure out: what was being worked on, what got decided, "
      "and any pending threads. Hold the gist in working memory; the user "
      "may refer back to it. Reply with a short summary (a few bullet "
      "points) of what you recovered. Do NOT re-execute any actions "
      "described in the past session."
    )
  recall_msg = IncomingMessage(
    event_type="im.message.receive_v1",
    chat_id=chat_id,
    sender_id="",  # synthetic — not from a real user
    message_id=f"recall_{info.uuid[:8]}_{int(time.time())}",
    msg_type="text",
    text=prompt,
    create_time=str(int(time.time() * 1000)),
    is_internal=True,
  )
  channel.push_back(recall_msg)
  return ""


async def _handle_btw(
  channel: LarkChannel,
  chat_id: str,
  coding_agent: CodingAgent,
  sdk_session_id: str,
  question: str,
) -> None:
  """Answer a `/btw` side question and post it as an ephemeral card.

  Ephemerality is enforced on Nemo's side here: the answer card is sent
  WITHOUT ``db.record_sent`` / ``_register_msg``, so it never lands in
  the SQLite ``messages`` table the agent reads back as chat history.
  Combined with the adapter forking (or, pre-first-turn, never
  persisting) the SDK session, the answer can never re-enter the
  agent's context. (The inbound ``/btw`` line itself
  is still recorded like any other command — only the answer and any
  reasoning are kept out of history.)
  """
  answer = ""
  try:
    answer = await coding_agent.side_question(question, sdk_session_id)
  except Exception as exc:  # never let a side question crash the loop
    log.warning("side_question raised: %s", exc)
    answer = f"⚠️ btw failed: {exc}"
  if not answer:
    answer = (
      "btw isn't supported by the current agent. Side questions are "
      "Claude-only — switch with `/agent claude`."
    )
  body = (
    f"{answer}\n\n"
    f"<font color='grey'>Ephemeral — this side answer is not saved to "
    f"the conversation.</font>"
  )
  card = cards.build_markdown_card(body, title="💬 btw", color="indigo")
  try:
    await channel.send_card(chat_id, card)
  except Exception as exc:
    log.warning("Failed to send btw card: %s", exc)


def _format_session_delete_result(
  action: str, result: SessionDeleteResult,
) -> str:
  if result.not_found:
    return (
      f"No session matches `{result.not_found}` in this project. "
      f"Run `/session list` to see what's available."
    )
  if result.ambiguous:
    ambig = ", ".join(f"`{m.uuid[:8]}`" for m in result.ambiguous[:5])
    return (
      f"`{action}` target is ambiguous — matches {ambig}. "
      f"Use more characters from the uuid."
    )

  parts: list[str] = []
  if result.deleted:
    by_agent: dict[str, int] = {}
    for s in result.deleted:
      by_agent[s.agent] = by_agent.get(s.agent, 0) + 1
    detail = ", ".join(f"{count} {agent}" for agent, count in sorted(by_agent.items()))
    parts.append(f"Removed {len(result.deleted)} session(s) ({detail}).")
  elif not result.skipped_active:
    parts.append("No sessions matched the purge criteria.")

  if result.skipped_active:
    skipped = ", ".join(f"`{s.uuid[:8]}`" for s in result.skipped_active[:5])
    more = (
      "" if len(result.skipped_active) <= 5
      else f" (+{len(result.skipped_active) - 5} more)"
    )
    parts.append(
      f"Skipped {len(result.skipped_active)} active session(s) still in use "
      f"by a running daemon: {skipped}{more}."
    )

  if result.failures:
    failures = ", ".join(
      f"`{f.session.uuid[:8]}`: {f.error}" for f in result.failures[:3]
    )
    more = "" if len(result.failures) <= 3 else f" (+{len(result.failures) - 3} more)"
    parts.append(f"Failed to remove {len(result.failures)} session(s): {failures}{more}")

  return " ".join(parts)


async def _handle_session_rm(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  target: str,
  db: Database,
) -> None:
  from . import sessions as _sessions
  if not target.strip():
    await _send_response(channel, chat_id, "Usage: `/session rm <uuid prefix>`", db)
    return
  result = _sessions.remove_session(project_dir, target)
  await _send_response(channel, chat_id, _format_session_delete_result("rm", result), db)


async def _handle_session_purge(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  target: str,
  current_sdk_session_id: str,
  db: Database,
) -> None:
  from . import sessions as _sessions
  result = _sessions.purge_sessions(
    project_dir,
    older_than_uuid_or_prefix=target,
    current_uuid=current_sdk_session_id,
  )
  await _send_response(
    channel, chat_id, _format_session_delete_result("purge", result), db)


# Marker prefixing the synthetic prompt that `/session recall` injects.
# Shared so the turn loop can recognise a recall turn (its first SDK token
# can take a while — resume + reading the past transcript) and surface a
# placeholder working card up front instead of leaving the user staring at
# the recall ack during the silence. Canonical definition lives in
# nemo.sessions so the picker's synthetic-session filter can't drift.
from .sessions import RECALL_PROMPT_PREFIX as _RECALL_PROMPT_PREFIX


# When an SDK turn times out the underlying CLI/agent is usually choking on a
# heavy context that's been asked to do too much at once. The next user turn
# gets this preamble so the agent paces itself instead of repeating the
# overrun. One-shot per timeout — cleared on /clear or after one use.
_PACING_HINT_PREFIX = (
  "[Nemo 系统提示] 上一回合超时了——通常是上下文较重、一次想做太多事造成的。"
  "这一回合请放慢节奏：把工作拆成多个小步，每回合只做一步，做完等用户确认再继续，"
  "不要试图一次完成所有事。\n\n"
  "（以下是用户的新消息）\n"
)


def _format_rate_limit_notice(event: RateLimitNoticeEvent) -> str:
  """Render a RateLimitNoticeEvent as a one-line banner string.

  Returns "" when the status is "allowed" (limit cleared) so callers can use
  truthiness to know whether to show or hide the banner.
  """
  status = (event.status or "").lower()
  if status == "allowed":
    return ""

  if status == "rejected":
    head = "⛔ Rate limit hit"
  elif status == "allowed_warning":
    head = "⚠️ Rate limit warning"
  else:
    head = f"Rate limit: {status}" if status else "Rate limit"

  bits = [head]
  if event.rate_limit_type:
    bits.append(f"({event.rate_limit_type})")
  if event.utilization is not None:
    try:
      bits.append(f"{event.utilization * 100:.0f}% used")
    except Exception:
      pass
  if event.resets_at:
    delta = int(event.resets_at - time.time())
    if delta > 0:
      if delta < 60:
        bits.append(f"resets in {delta}s")
      elif delta < 3600:
        # Ceiling so "resets in N min" doesn't visibly tick down by a minute
        # within the first second of being shown.
        mins = -(-delta // 60)
        bits.append(f"resets in {mins}m")
      else:
        h, rem = divmod(delta, 3600)
        mins = -(-rem // 60)
        if mins == 60:
          h += 1
          mins = 0
        bits.append(f"resets in {h}h {mins}m" if mins else f"resets in {h}h")
  return " ".join(bits)


_COMPACT_TRIGGER_LABEL = {"auto": "自动", "manual": "手动"}


def _format_compact_started(event: CompactStartedEvent) -> str:
  """Render a CompactStartedEvent as a one-line timeline step.

  Fires from the SDK's PreCompact hook just before the CLI begins
  summarising the conversation. We only know the trigger here — tokens
  and duration are not known until the matching CompactNoticeEvent.
  """
  label = _COMPACT_TRIGGER_LABEL.get(event.trigger, event.trigger or "")
  if label:
    return f"🗜 上下文{label}压缩中…"
  return "🗜 上下文压缩中…"


def _format_compact_notice(event: CompactNoticeEvent) -> str:
  """Render a CompactNoticeEvent as a one-line timeline step.

  Emitted on the matching SystemMessage(subtype="compact_boundary") after
  the CLI finishes compacting; carries pre/post tokens and duration. The
  paired CompactStartedEvent step (if present) lives just above this one
  in the timeline.
  """
  label = _COMPACT_TRIGGER_LABEL.get(event.trigger, event.trigger or "")
  parts: list[str] = []
  if event.pre_tokens and event.post_tokens:
    parts.append(f"{event.pre_tokens:,} → {event.post_tokens:,} tokens")
  elif event.pre_tokens:
    parts.append(f"{event.pre_tokens:,} tokens")
  if event.duration_ms:
    parts.append(f"{event.duration_ms / 1000:.1f}s")
  detail = " · ".join(parts)
  head = f"🗜 上下文已{label}压缩" if label else "🗜 上下文已压缩"
  return f"{head}（{detail}）" if detail else head


def _endpoint_change_note(
  old_endpoint_key: str, new_endpoint_key: str, sdk_session_id: str,
) -> str:
  """One-line trailing note shown after ``/model`` when the upstream
  endpoint actually changed.

  Returns ``""`` when the endpoint did not change (e.g. opus↔sonnet on
  default Anthropic) so a routine model swap stays a one-line confirm.
  When the endpoint flipped, the per-endpoint session isolation makes
  the new model blind to the other endpoint's transcript — surface
  that explicitly so users don't think the bot "forgot" anything.
  """
  if old_endpoint_key == new_endpoint_key:
    return ""
  if sdk_session_id:
    return (f" Resuming this endpoint's prior conversation "
            f"(session `{sdk_session_id[:8]}`); the other endpoint's "
            f"history is kept separately.")
  return (" Fresh conversation on this endpoint — the previous "
          "endpoint's history is preserved, switch back to continue it.")


def _model_filter_label(filter_text: str) -> str:
  """Render a USER-TYPED filter safely inside card markdown.

  The filter is arbitrary message text, so it must not smuggle markup
  into the card: a raw ``<name>`` opens a stray tag (Lark renders it
  verbatim) and a backtick would break the surrounding code span. Angle
  brackets are swapped for look-alikes and backticks for quotes; the
  result is capped so a long filter cannot bloat the card.
  """
  # Collapse whitespace first: a blank line inside the <font>-wrapped
  # hint/footer would split the markdown block and leak a bare </font>.
  text = " ".join(filter_text.split()).replace("<", "‹").replace(">", "›")
  text = text.replace("`", "'")
  return text if len(text) <= 60 else text[:60] + "…"


def _model_picker_options(
  catalog: ModelCatalog, filter_text: str = "",
) -> list[tuple[str, str]]:
  """Flatten the model catalog into ``(display_label, model_name)``
  pairs for the picker dropdown.

  Visible models come first (the everyday picks), then API-only slugs
  with a `(API-only)` suffix, then aliases pointing at their canonical
  name. ``hidden`` legacy entries are normally omitted — but since
  ``/model <text>`` now filters rather than selects, a filter is the only
  way left to reach them, so matching legacy slugs are included (marked
  ``(Legacy)``) whenever a filter is given.

  ``filter_text`` is a case-insensitive substring matched against both
  the display label and the canonical model name, so ``opus`` finds the
  ``claude-opus-*`` family and the native alias.
  """
  options: list[tuple[str, str]] = []
  seen: set[str] = set()
  for name in catalog.visible:
    options.append((name, name))
    seen.add(name)
  for name in getattr(catalog, "api_only", ()):
    label = f"{name} (API-only)"
    options.append((label, name))
    seen.add(name)
  for alias, full in catalog.aliases.items():
    if alias in seen:
      continue
    options.append((f"{alias} (native alias)" if alias == full else f"{alias} → {full}", alias))
    seen.add(alias)
  needle = filter_text.strip().lower()
  if not needle:
    return options
  for name in getattr(catalog, "hidden", ()):
    if name in seen:
      continue
    if needle in name.lower():
      options.append((f"{name} (Legacy)", name))
      seen.add(name)
  return [
    pair for pair in options
    if needle in pair[0].lower() or needle in pair[1].lower()
  ]


async def _send_model_picker(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  ctx: commands.AgentContext,
  db: Database,
  filter_text: str = "",
) -> None:
  """Send the interactive `/model` picker card.

  ``filter_text`` narrows the dropdown to matching models — the text
  after ``/model`` is a filter, never a direct selection, so an exact
  slug still needs a Submit click.

  If there are no options, send a short explanation without a dropdown.
  """
  filter_text = filter_text.strip()
  catalog = await asyncio.to_thread(model_catalog_for_agent, ctx.agent, project_dir)
  options = _model_picker_options(catalog, filter_text)
  if not options and filter_text:
    await _send_response(
      channel, chat_id,
      f"No model matches `{_model_filter_label(filter_text)}` for agent "
      f"**{ctx.agent}**. Run `/model` to see the available options.",
      db,
    )
    return
  if not options:
    await _send_response(
      channel, chat_id,
      f"Current model: **{ctx.model}** (agent **{ctx.agent}**)\n\n"
      f"{catalog.note or 'No models available.'}",
      db,
    )
    return
  if filter_text:
    hint = (
      f"Showing {len(options)} model(s) matching "
      f"`{_model_filter_label(filter_text)}`. Pick one and click Submit."
    )
  else:
    hint = "Pick a model and click Submit. Or type `/model FILTER` to narrow it."
  card = cards.build_model_picker_card(
    options,
    current_model=ctx.model,
    current_agent=ctx.agent,
    chat_id=chat_id,
    info=catalog.note if not filter_text else "",
    hint=hint,
  )
  try:
    msg_id = await channel.send_card(chat_id, card)
    db.record_sent(msg_id, text="Switch Model", chat_id=chat_id)
    _register_msg(msg_id, chat_id)
  except Exception as e:
    log.error("Model picker send failed: %s", e)
    await _send_response(
      channel, chat_id,
      "Couldn't open the model picker. Run `/model` to try again.",
      db,
    )


async def _lock_model_picker(
  channel: LarkChannel,
  picker_msg_id: str,
  *,
  agent: str,
  model: str,
  ok: bool = True,
  attempted: str = "",
  reason: str = "",
) -> None:
  """PATCH a submitted /model picker into its locked confirmation state.

  Removes the dropdown + Submit button (the card is rebuilt without a
  form) so the picker can't be re-submitted with a now-stale model
  list, and shows the current agent + model. No-op when the card id
  wasn't propagated.
  """
  if not picker_msg_id:
    return
  try:
    card = cards.build_model_switched_card(
      agent=agent, model=model, ok=ok, attempted=attempted, reason=reason)
    await channel.update_card(picker_msg_id, card)
    log.info("Locked /model picker %s (ok=%s agent=%s model=%s)",
             picker_msg_id, ok, agent, model)
  except Exception as exc:
    log.warning("Picker confirm-lock update failed: %s", exc)


def _agent_picker_options() -> list[tuple[str, str]]:
  """List agents in stable order; their model defaults resolve on Submit."""
  agents: tuple[AgentKind, ...] = (
    "claude", "claude-cli", "codex", "opencode", "antigravity", "doubao")
  return [(name, name) for name in agents]


async def _send_agent_picker(
  channel: LarkChannel,
  chat_id: str,
  ctx: commands.AgentContext,
  db: Database,
) -> None:
  """Send the interactive `/agent` picker card — mirrors `_send_model_picker`."""
  options = _agent_picker_options()
  info = (
    "Switching resets the model to that agent's default and keeps each "
    "agent's last session id separately, so flipping back resumes the "
    "prior conversation."
  )
  hint = "Pick an agent and click Submit. Or type `/agent NAME` directly."
  card = cards.build_agent_picker_card(
    options,
    current_agent=ctx.agent,
    current_model=ctx.model,
    chat_id=chat_id,
    info=info,
    hint=hint,
  )
  try:
    msg_id = await channel.send_card(chat_id, card)
    db.record_sent(msg_id, text="Switch Agent", chat_id=chat_id)
    _register_msg(msg_id, chat_id)
  except Exception as e:
    log.error("Agent picker send failed: %s", e)
    await _send_response(
      channel, chat_id,
      f"Current agent: **{ctx.agent}** (model **{ctx.model}**)\n\n"
      f"Available: {', '.join(f'`{k}`' for k in sorted(AGENT_KINDS))}. {info}\n\n"
      f"Usage: `/agent NAME`",
      db,
    )


async def _lock_agent_picker(
  channel: LarkChannel,
  picker_msg_id: str,
  *,
  agent: str,
  model: str,
  ok: bool = True,
  attempted: str = "",
  reason: str = "",
) -> None:
  """PATCH a submitted /agent picker into its locked confirmation state.

  Same role as ``_lock_model_picker``: removes the dropdown + Submit
  button so the picker can't be re-submitted, and shows the resulting
  agent + model. No-op when there is no picker card id to lock (e.g.
  the submit came from /agent <name> typed directly).
  """
  if not picker_msg_id:
    return
  try:
    card = cards.build_agent_switched_card(
      agent=agent, model=model, ok=ok, attempted=attempted, reason=reason)
    await channel.update_card(picker_msg_id, card)
    log.info("Locked /agent picker %s (ok=%s agent=%s model=%s)",
             picker_msg_id, ok, agent, model)
  except Exception as exc:
    log.warning("Agent picker confirm-lock update failed: %s", exc)


# Each session is its own card block (markdown + Recall button), so cap the
# count to keep the card from getting absurdly tall on mobile.
_SESSION_PICKER_LIMIT = 18


def _session_picker_options(
  project_dir: str, current_sdk_session_id: str = "", query: str = "",
) -> list[tuple[str, str]]:
  """Flatten past sessions into ``(description_markdown, uuid)`` pairs,
  newest first, for the recall picker.

  Each description is a small markdown block — a bold meta line
  (``<uuid8> · <agent> · <model> · <age>`` + a current-session tag), the
  first user prompt, and the most recent user prompt(s) — so the operator
  can recognise a session at a glance without `/session list`. Surfacing the
  recent prompts (not just the first) matters: a session that opened with a
  bare "hi" would otherwise be unrecognisable even though later turns carry
  the real topic. Internal recall/digest sub-sessions are filtered out so
  they don't eat picker slots. The card renders one Recall button per block.

  With ``query`` set, search all user and assistant messages, including
  those outside the picker preview.
  """
  from . import sessions as _sessions
  now = time.time()
  out: list[tuple[str, str]] = []
  recallable = [
    s for s in _sessions.list_sessions(project_dir)
    if _sessions.is_recallable(s)
  ]
  if query:
    recallable = _sessions.search_sessions(recallable, query)
  for s in recallable[:_SESSION_PICKER_LIMIT]:
    age = max(0, int(now - s.mtime))
    if age < 3600:
      when = f"{age // 60}m ago"
    elif age < 86400:
      when = f"{age // 3600}h ago"
    else:
      when = f"{age // 86400}d ago"
    bits = [f"`{s.uuid[:8]}`", s.agent]
    if s.model:
      bits.append(s.model)
    bits.append(when)
    meta = " · ".join(bits)
    if s.uuid == current_sdk_session_id:
      meta += " · _(current)_"
    lines = [f"**{meta}**"]
    first = (s.first_user_text or "").replace("\n", " ").strip()
    if first:
      lines.append(first[:120])
    # Most recent user prompts (oldest-first in last_user_texts) surface the
    # session's current topic; drop any that duplicate the first line.
    for recent in [
      t.replace("\n", " ").strip() for t in s.last_user_texts[-2:]
    ]:
      if recent and recent != first:
        lines.append(f"· {recent[:120]}")
    out.append(("\n".join(lines), s.uuid))
  return out


async def _send_session_picker(
  channel: LarkChannel,
  chat_id: str,
  project_dir: str,
  db: Database,
  current_sdk_session_id: str = "",
  query: str = "",
) -> None:
  """Send the interactive `/session recall` picker card.

  With ``query`` only sessions with matching messages are offered.
  Falls back to a plain-text message when there is nothing to pick (so the
  user still gets a useful answer instead of an empty list)."""
  options = _session_picker_options(project_dir, current_sdk_session_id, query)
  if not options:
    where = f"No past sessions found in `{project_dir}`."
    if query:
      where = (f"No past conversation messages in `{project_dir}` mention `{query}`. "
               f"Run `/session recall` to browse them all.")
    await _send_response(channel, chat_id, where, db)
    return
  if query:
    hint = f"Sessions with messages mentioning `{query}`. Pick one and click Recall."
  else:
    hint = "Pick a session and click Recall. Or type `/session recall UUID`."
  card = cards.build_session_picker_card(options, chat_id=chat_id, hint=hint)
  try:
    msg_id = await channel.send_card(chat_id, card)
    db.record_sent(msg_id, text="Recall Session", chat_id=chat_id)
    _register_msg(msg_id, chat_id)
  except Exception as e:
    log.error("Session picker send failed: %s", e)
    await _send_response(
      channel, chat_id,
      "Couldn't render the session picker. Use `/session list` then "
      "`/session recall UUID`.",
      db,
    )


async def _lock_session_picker(
  channel: LarkChannel,
  picker_msg_id: str,
  *,
  uuid: str,
  agent: str = "",
  model: str = "",
) -> None:
  """PATCH a submitted /session recall picker into its locked state.

  Collapses the per-session list + Recall buttons to a single confirmation
  so the same pick can't be re-clicked. No-op without a card id (e.g. the
  recall was typed directly)."""
  if not picker_msg_id:
    return
  try:
    card = cards.build_session_recalled_card(uuid=uuid, agent=agent, model=model)
    await channel.update_card(picker_msg_id, card)
    log.info("Locked /session recall picker %s (uuid=%s)", picker_msg_id, uuid[:8])
  except Exception as exc:
    log.warning("Session picker confirm-lock update failed: %s", exc)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def _preset_name_or_remote(model: str, endpoint_key: str, agent: str) -> str:
  """Map a live (remote id, endpoint URL) back to the preset NAME, if any.

  ``preset_name_for_endpoint`` is the inverse of preset resolution: once a
  preset is active ``model`` holds the resolved *remote id* (e.g.
  ``deepseek-v4-flash`` — any ``oc-`` prefix lost) and ``endpoint_key`` the
  preset's base URL. Reverse-resolving recovers the name the user picked in
  /model. Plain models on the default endpoint (no ``endpoint_key``) pass
  through unchanged.
  """
  if endpoint_key:
    from .presets import preset_name_for_endpoint
    name = preset_name_for_endpoint(model, endpoint_key, agent)
    if name:
      return name
  return model


def _restart_model_arg(model: str, endpoint_key: str, agent: str) -> str:
  """The value to pass as ``--model`` when relaunching the daemon.

  ``--model`` at startup only routes preset *names* through the endpoint
  registry, so /restart and /upgrade must relaunch with the preset NAME —
  handing the resolved remote id straight to the next boot makes it send the
  remote id to the default endpoint and every turn fails "model not found"
  (including the forked /btw CLI exiting 1).
  """
  return _preset_name_or_remote(model, endpoint_key, agent)


def _display_model(model: str, endpoint_key: str, agent: str) -> str:
  """User-facing model label for tabs and start cards.

  The daemon's ``model`` is the SDK-facing *remote* id, which drops the
  preset's prefix — ``oc-deepseek-v4-flash`` and official ``deepseek-v4-flash``
  both become ``deepseek-v4-flash``, so the model tab can't tell providers
  apart. Reverse-resolve to the preset NAME (what the user actually picked)
  so the tab / start card distinguish presets that share a remote id.
  """
  return _preset_name_or_remote(model, endpoint_key, agent)


def _cancellation_is_ours() -> bool:
  """True when the task we are running in has ITSELF been cancelled.

  ``asyncio.CancelledError`` reaches us from two very different sources: the
  SDK turn cancelling itself in response to an interrupt (``SDKThread``'s
  retry loop raises a synthetic one — see ``_interrupt_and_drain``), or a
  genuine shutdown cancelling the daemon's loop task. Only the second must
  escape. ``Task.cancelling()`` is the discriminator: it is nonzero only
  when a cancellation was requested on THIS task, which a turn raising its
  own ``CancelledError`` never does.
  """
  current = asyncio.current_task()
  return current is not None and current.cancelling()


@dataclasses.dataclass
class _MeetingRecording:
  segments: list[VoiceTranscriptEvent] = dataclasses.field(default_factory=list)
  complete: bool = False


@dataclasses.dataclass
class _DictationNotice:
  channel: LarkChannel
  chat_id: str
  db: Database
  task: asyncio.Task[str | None] | None = None

  async def send(self) -> str | None:
    return await _send_response(
      self.channel, self.chat_id, "部分会议音频未能转写，请检查听写服务的登录状态、权限和额度。", self.db)

  def notify(self) -> None:
    if self.task is None:
      self.task = asyncio.create_task(self.send())

  async def finish(self) -> None:
    if self.task is None or not await self.task:
      await self.send()


type _MeetingTranscriptHistory = list[VoiceTranscriptEvent | _MeetingRecording]


def _meeting_transcript_segments(history: _MeetingTranscriptHistory) -> list[VoiceTranscriptEvent]:
  return [event for slot in history
          for event in (slot.segments if isinstance(slot, _MeetingRecording) else (slot,))]


def _live_meeting_transcript(
  history: _MeetingTranscriptHistory,
) -> tuple[list[VoiceTranscriptEvent], list[VoiceTranscriptEvent]]:
  for index, slot in enumerate(history):
    if isinstance(slot, _MeetingRecording) and not slot.complete:
      # A recorder can still append to this slot. Later speech can appear
      # in the live preview, but sealing it would shift the saved cursor.
      return (
        _meeting_transcript_segments(history[:index + 1]),
        _meeting_transcript_segments(history[index + 1:]),
      )
  return _meeting_transcript_segments(history), []


async def _refresh_meeting_controls(redraw: Callable[[], None]) -> None:
  # The working-card writer synchronously waits on the channel's own loop.
  try:
    await asyncio.to_thread(redraw)
  except Exception as exc:
    log.warning("Could not render meeting controls: %s", exc)


async def _settle_meeting_publication(
  ready: asyncio.Task[None], publication: asyncio.Task[None], *, recording: bool,
) -> None:
  # The live card writer still references the current turn. Offline
  # finalization uses snapshots and can continue after the turn releases it.
  await ready
  if not recording:
    await publication


async def _interrupt_and_drain(
  coding_agent: CodingAgent,
  sdk_task: "asyncio.Task[object]",
  timeout: float = 10.0,
) -> str:
  """Interrupt the running turn for a stop/esc and wait for it to wind down.

  Returns a short status for logging: ``"clean"`` (turn ended on its own),
  ``"aborted"`` (the turn cancelled itself in response to the interrupt),
  or ``"forced"`` (interrupt raised, task force-cancelled).

  The subtle case this exists for: stop pressed while the turn is inside a
  reconnect loop (e.g. SDK #788 stale-leak-resume). ``interrupt()`` calls
  ``cancel()``, so the turn raises ``asyncio.CancelledError`` to abort the
  reconnect — exactly what stop wants. But ``CancelledError`` is a
  ``BaseException``, so the old ``except Exception`` let it escape to the
  main loop's loop-level ``except asyncio.CancelledError``, which set
  ``running = False`` and tore the whole daemon down. Stop must only
  interrupt the turn (AGENTS.md), so swallow the turn task's own
  cancellation here — while still re-raising if *this* caller is the one
  genuinely being cancelled (a real shutdown).
  """
  try:
    await coding_agent.interrupt()
    await asyncio.wait_for(sdk_task, timeout=timeout)
    return "clean"
  except asyncio.CancelledError:
    if _cancellation_is_ours():
      raise  # we ourselves are being cancelled → genuine shutdown
    return "aborted"
  except Exception as exc:
    log.warning("SDK interrupt failed (%s), cancelling task", exc)
    sdk_task.cancel()
    return "forced"


async def _start_replacement_agent(
  current: CodingAgent, replacement: CodingAgent, project_dir: str, model: str, resume: str,
) -> None:
  try:
    await replacement.start(project_dir, model, resume=resume)
  except (Exception, asyncio.CancelledError):
    try:
      await replacement.stop()
    except Exception:
      log.exception("Failed to clean up the replacement agent")
    raise
  try:
    await current.stop()
  except Exception:
    log.exception("Failed to stop the previous agent")


def _persist_cleared_session(
  db: Database, chat_id: str, agent: str, endpoint_key: str,
) -> None:
  """Write a ``/clear`` through to the DB immediately.

  The next resume id is recorded when the backend emits a session event or
  completes a turn. Clear the stored id immediately so a restart before that
  event cannot resume the conversation the user just cleared
  (2026-12-07, group oc_623b670a…: ``/clear`` and ``/restart`` four seconds
  apart put the reimbursement work into the pre-clear session, so recalling
  it showed the session's *first* prompt — an unrelated Google-account
  question — instead of the reimbursement topic). Clearing the stored id
  here makes "cleared" durable the moment the command is accepted.
  """
  db.set_sdk_session_id(chat_id, "", agent, endpoint_key)


async def main_loop(
  chat_id: str,
  project_dir: str,
  model: str,
  agent: AgentKind = "claude",
  permission_mode: str = "bypassPermissions",
  effort: str = "",
  system_prompt: str = "",
  endpoint: EndpointConfig | None = None,
  endpoint_key: str = "",
  startup_notice: str = "",
) -> int:
  """Run the agent main loop."""
  session_id = str(uuid.uuid4())

  credentials = load_credentials()
  if not credentials:
    log.error("No credentials configured")
    return 1

  channel = LarkChannel(chat_id)
  await channel.start()
  system_prompt = "\n\n".join(filter(None, (
    system_prompt, channel.reply_format_hint, channel.meeting_policy,
  )))
  if channel.meeting_policy:
    log.info("Agent-mediated meeting joins enabled for chat %s", chat_id)

  # Resolve operator & bot
  operator_open_id = ""
  bot_open_id = ""
  try:
    email = credentials.get("email", "")
    operator_open_id, bot_open_id = await channel.resolve_operator_and_bot(email)
  except Exception as e:
    log.warning("Operator/bot lookup failed: %s", e)

  # Database
  db = Database(project_dir)

  # Let LarkChannel recover quoted-message text from our own DB when the
  # Lark API can't (e.g. interactive cards lose body content on get_message).
  def _db_parent_lookup(mid: str) -> str | None:
    return _recorded_parent_text(db.lookup_parent_message(mid))

  channel.parent_lookup = _db_parent_lookup

  # Clean stale sessions (preserve sdk_session_id for resume).
  # Per-(agent, endpoint) lookup so switching agents or endpoints
  # on a chat doesn't feed a Claude UUID into Codex (or vice versa), and
  # doesn't replay a transcript whose thinking blocks were signed by a
  # different upstream — the right answer is always to start that slot
  # fresh while leaving other slots' stored ids intact for when the user
  # switches back.
  _resume_sdk_id = ""
  try:
    old_owner = db.get_chat_owner(chat_id)
    if old_owner:
      _resume_sdk_id = db.get_sdk_session_id(chat_id, agent, endpoint_key)
      log.info("Cleaning stale session %s (sdk[%s/%s]=%s)", old_owner,
               agent, endpoint_key or "default",
               _resume_sdk_id[:8] if _resume_sdk_id else "none")
      db.deactivate(old_owner)
  except Exception as e:
    log.warning("Stale cleanup error: %s", e)

  # Ensure workspace tag and claim group
  await channel.ensure_workspace_claimed(project_dir, model)

  # Detect need_mention: nemo-managed groups (with workspace tag) or
  # 1-on-1 groups default to False. Other multi-human groups default to True.
  # Can be overridden via group config.
  from . import group_config as gcfg
  gc = gcfg.load_config(channel.token, chat_id)
  if "need_mention" in gc:
    need_mention = bool(gc["need_mention"])
  else:
    need_mention = True
    try:
      info = await channel.get_chat_info(chat_id)
      desc = str(info.get("description", "") or "")
      if "workspace:" in desc:
        # Nemo-managed group (created by auto_create_chat)
        need_mention = False
      else:
        members = await channel.get_chat_members(chat_id)
        human_count = sum(1 for m in members if m.get("member_id") != bot_open_id)
        if human_count <= 1:
          need_mention = False
    except Exception as e:
      log.warning("Failed to detect need_mention, defaulting to True: %s", e)

  # Activate session
  db.activate(
    session_id, chat_id, model,
    operator_open_id=operator_open_id,
    bot_open_id=bot_open_id,
    need_mention=need_mention,
  )
  log.info("Session %s activated (chat=%s bot=%s operator=%s need_mention=%s)",
           session_id, chat_id, bot_open_id[:16] if bot_open_id else "?",
           operator_open_id[:16] if operator_open_id else "?", need_mention)

  # autoesc: when True, a new user message arriving during an in-flight
  # turn auto-cancels the running turn before being processed.
  autoesc = bool((db.get_session(session_id) or {}).get("autoesc"))

  coding_agent = build_coding_agent(
    agent,
    credentials, chat_id, db, channel,
    permission_mode=permission_mode,
    system_prompt=system_prompt,
    endpoint=endpoint,
  )
  resolved_model = await asyncio.to_thread(coding_agent.resolve_model, project_dir, model)

  # Send start card
  log.info("Sending start card to %s", chat_id)
  from nemo import __version__
  folder = os.path.basename(project_dir) or project_dir
  start_lines = [f"📂 `{folder}`  ·  pid `{os.getpid()}`"]
  if model == "default":
    start_lines.append("Model selection: agent default")
  if _resume_sdk_id:
    start_lines.append(f"Session `{_resume_sdk_id[:8]}` resumed")
  if startup_notice:
    start_lines.append(f"⚠️ {startup_notice}")
  start_note = project_dir
  start_card = cards.build_card(
    f"Nemo v{__version__} ({agent} · {_display_model(resolved_model, endpoint_key, agent)})",
    body="\n".join(start_lines),
    color="blue",
    note=start_note,
  )
  try:
    msg_id = await channel.send_card(chat_id, start_card)
    log.info("Start card sent: %s", msg_id)
  except Exception as e:
    log.error("Start card failed: %s", e)
    err_msg = str(e)
    if "230002" in err_msg or "NOT be out of the chat" in err_msg:
      return 1

  _heartbeat_task: asyncio.Task | None = None
  from .config import load_relay_config
  relay_url, _ = load_relay_config()
  if relay_url:
    async def _heartbeat_loop():
      while True:
        await asyncio.sleep(30)
        await channel.send_heartbeat(resolved_model)

    _heartbeat_task = asyncio.create_task(_heartbeat_loop())

  # Resume previous SDK session if available
  _sdk_session_id: str = _resume_sdk_id
  # Track which upstream endpoint the running session belongs to so we
  # never resume a transcript across endpoints — see the comment on
  # ``db.get_sdk_session_id`` for why.
  _endpoint_key: str = endpoint_key

  def _effort_scope() -> tuple[str, str, str]:
    return agent, coding_agent.effort_endpoint() or _endpoint_key, resolved_model

  backend_effort = EffortOptions()

  def _effort_tab_value(override: str) -> str:
    if override:
      return override
    if backend_effort.current:
      return f"Default {backend_effort.current}"
    if backend_effort.default:
      return f"Catalog {backend_effort.default}"
    return ""

  async def _configure_effort(
    runtime: CodingAgent, scope: tuple[str, str, str], selected_model: str, requested: str = "",
  ) -> tuple[str, EffortOptions]:
    options = await asyncio.to_thread(runtime.effort_options, project_dir, scope[2])
    level = requested or db.get_model_effort(chat_id, *scope)
    if requested == "default":
      level = ""
    if level:
      if level not in (options.levels or ()):
        effective = dict(options.aliases).get(level)
        if effective and effective in (options.levels or ()):
          await _send_response(
            channel, chat_id, f"Effort for `{selected_model}`: `{level}` → `{effective}`.", db,
          )
          level = effective
      if level not in (options.levels or ()):
        available = ", ".join(options.levels or ()) or "unavailable"
        detail = f"Effort `{level}` is unavailable for `{selected_model}`. Native levels: {available}."
        if requested:
          raise ValueError(detail)
        await _send_response(channel, chat_id, detail + " Using backend settings.", db)
        level = ""
    runtime.set_effort(level)
    return level, options

  async def _restore_effort(requested: str = "") -> str:
    nonlocal backend_effort
    level, backend_effort = await _configure_effort(coding_agent, _effort_scope(), model, requested)
    return level

  try:
    boot_effort = await _restore_effort(effort)
  except ValueError as exc:
    await _send_response(channel, chat_id, str(exc), db)
    db.deactivate(session_id)
    if _heartbeat_task is not None:
      _heartbeat_task.cancel()
    await channel.stop()
    db.close()
    return 1
  _active_effort_scope = _effort_scope()
  _effort_picker: tuple[str, tuple[str, str, str], str, tuple[str, ...]] | None = None

  # Snapshot saved at each /clear so /undo-clear can restore the
  # session id that was active just before the user reset. Held in
  # process memory only — does not survive a daemon restart.
  _prev_sdk_session_id: str = ""
  if _sdk_session_id:
    log.info("Resuming SDK session %s", _sdk_session_id[:8])
  try:
    await coding_agent.start(project_dir, model, resume=_sdk_session_id)
  except Exception as e:
    log.error("SDK startup failed: %s", e)
    err_card = cards.build_card(
      "Error", body=f"Startup failed:\n\n{e}", color="red"
    )
    try:
      await channel.send_card(chat_id, err_card)
    except Exception as send_err:
      log.warning("Failed to send SDK startup error card: %s", send_err)
    # Structural startup failures (missing CLI / sidecar / credentials) do
    # not recover by retrying later turns. Exit so a supervisor can
    # restart us cleanly rather than stay in a half-alive zombie state
    # where every user message produces another obscure error.
    raise

  if coding_agent.supports_voice():
    log.info("Realtime meeting voice is available for the main conversation")

  if effort:
    db.set_model_effort(chat_id, *_effort_scope(), boot_effort)

  # Display the preset label and the effort that successfully started.
  await channel.update_status(
    _display_model(resolved_model, endpoint_key, agent), "idle", agent, effort=_effort_tab_value(boot_effort))

  # Context
  ctx = commands.AgentContext(
    _display_model(resolved_model, _endpoint_key, agent), project_dir, time.time())
  ctx.agent = agent
  ctx.effort = boot_effort
  main_loop_ref = asyncio.get_running_loop()
  # Proactive idle notifications: background-task completions / Monitor
  # fires surfaced by the SDK's between-turn drainer (Claude only — the
  # abstract no-op is harmless for codex/opencode). Registered once per
  # agent instance; the /agent switch path re-registers on the rebuilt
  # adapter below.
  # Idle-notification state, daemon-scoped so it survives the adapter rebuild
  # on /agent: the auto-turn budget (reset by any real user message) and the
  # strong refs to in-flight notification-card sends.
  _idle_budget = IdleTurnBudget()
  _monitor_cards = MonitorCards()
  _idle_send_tasks: set[asyncio.Task[None]] = set()
  # Task ids whose arming has already been announced this process. Hoisted
  # here (not next to the turn-path closure that fills it) because the idle
  # notifier needs the SAME set: a Monitor armed by a turn the CLI ran on its
  # own must not post a second marker for a watch the turn path announced.
  _announced_tasks: set[str] = set()

  # Daemon-owned watches (nemo/watches.py). The Claude adapter's Monitor
  # PreToolUse hook denies the tool call and hands its command HERE, so the
  # process, its card, and its reports all belong to this process: identity
  # is the spawn and lifecycle is the exit, instead of being reconstructed
  # from CLI events (which is what kept mis-attributing reports and letting
  # a watch be killed by its own notification, 2026-11-06, oc_9540cd47…).
  _watch_manager = WatchManager(
    on_start=lambda w: _start_watch_card(w),
    on_report=lambda w, text: _deliver_idle_card(
      channel, chat_id, _monitor_cards, w.watch_id, text,
      thread_anchor=w.root_msg_id),
    on_end=lambda w: _close_monitor_card(
      channel, _monitor_cards, w.watch_id, w.status),
    on_finished=lambda w: _finish_watch(w),
    spawn_cwd=project_dir,
    stop_dir=Path(os.path.expanduser("~/.nemo/watches")),
  )

  async def _start_watch_card(watch: Watch) -> None:
    await _post_monitor_marker(
      channel, chat_id, _monitor_cards, label="watch",
      item_id=watch.watch_id, description=watch.description,
      command=watch.command, timeout_ms=watch.timeout_ms,
      record_sent=lambda mid, text: db.record_sent(
        mid, text=text, chat_id=chat_id),
      thread_anchor=watch.root_msg_id)
    try:
      db.record_monitor(chat_id, watch.watch_id, watch.description)
    except Exception as e:
      log.warning("Failed to record watch %s: %s", watch.watch_id, e)

  def _finish_watch(watch: Watch) -> None:
    db.clear_monitor(watch.watch_id)
    if watch.thread_id:
      # A branch's watch wakes the BRANCH's model (or is skipped when the
      # branch is closing/gone). Never the main chat's queue.
      fork_mgr.wake_for_watch(watch)
      return
    if watch.status == "stopped":
      # Whoever stopped it already knows — waking the model would only add
      # an "已停止" turn nobody asked for.
      return
    channel.push_back(_watch_done_message(chat_id, watch))

  async def _arm_watch_scoped(
    tool_input: dict[str, object], *, thread_id: str = "",
    root_msg_id: str = "", cwd: str = "",
  ) -> tuple[bool, str]:
    """Shared body of the main armer and the /fork branch armer.

    ``thread_id == ""`` is the main chat; a fork passes its own thread id,
    its root message (card anchor), and its worktree (spawn cwd) so the watch
    is scoped to that branch.
    """
    command = tool_input.get("command")
    if not isinstance(command, str):
      return False, "Monitor 的 command 缺失或不是字符串，没有挂载任何监控。"
    description = tool_input.get("description")
    raw_timeout = tool_input.get("timeout_ms")
    timeout_ms = (
      raw_timeout if isinstance(raw_timeout, int)
      and not isinstance(raw_timeout, bool) else 0)
    return await _watch_manager.arm(
      chat_id=chat_id,
      description=description if isinstance(description, str) else "",
      command=command,
      timeout_ms=timeout_ms,
      thread_id=thread_id,
      root_msg_id=root_msg_id,
      cwd=cwd,
    )

  async def _arm_watch(tool_input: dict[str, object]) -> tuple[bool, str]:
    """Host side of the Monitor hook — runs on the main loop."""
    return await _arm_watch_scoped(tool_input)

  async def _arm_fork_watch(
    sess: ForkSession, tool_input: dict[str, object],
  ) -> tuple[bool, str]:
    """Monitor hook for a default (/fork full-access) branch.

    The watch's process runs in the branch's worktree, its cards land in the
    branch's thread, and its quota is the branch's own. ForkManager.open
    installs this only on a default branch; close()/shutdown stop its watches
    through ``_watch_manager.stop_thread``.
    """
    ws = sess.workspace
    if ws is None:
      return False, "这个分支没有工作区（只读分支不挂监控），没有挂载任何监控。"
    return await _arm_watch_scoped(
      tool_input, thread_id=sess.thread_id,
      root_msg_id=sess.root_msg_id, cwd=ws.path)

  coding_agent.set_watch_armer(_arm_watch, main_loop_ref)

  def _announce_started_on_loop(event: TaskStartedEvent) -> None:
    """Announce an arming surfaced by the idle drainer.

    Runs on the main loop, which is the very loop that has to perform the
    send — awaiting here would deadlock it, so this only schedules.
    """
    # Distinguishable from the turn-path arming on purpose: which path armed
    # a watch is not visible in the card, and the e2e for this bug has to
    # prove the arming came through the drainer (2026-10-30).
    log.info("Background task started from the idle drainer: task=%s "
             "tool=%s desc=%r", event.task_id, event.tool_name or "?",
             event.description[:120])
    task = asyncio.ensure_future(_announce_monitor_started(
      channel, chat_id, _monitor_cards, _announced_tasks,
      lambda tid, desc: db.record_monitor(chat_id, tid, desc),
      lambda mid, text: db.record_sent(mid, text=text, chat_id=chat_id),
      event))
    _idle_send_tasks.add(task)
    task.add_done_callback(_idle_send_tasks.discard)

  coding_agent.set_idle_notifier(
    _idle_notifier_for(
      channel, chat_id, _idle_budget, _idle_send_tasks, main_loop_ref,
      _monitor_cards, db.clear_monitor, _announce_started_on_loop))
  running = True
  _dissolve_on_exit = False
  # In-flight `/btw` side questions spawned during a running turn. Kept
  # daemon-scoped (not turn-scoped) so an answer started in turn N can
  # still arrive after turn N ends without its task being GC'd.
  _btw_tasks: set[asyncio.Task[None]] = set()
  _diff_tasks: set[asyncio.Task[None]] = set()
  # In-flight `/fork` open/close tasks — spawned fire-and-forget so opening a
  # fork (which starts a separate SDK subprocess) never blocks the main loop
  # or the in-turn signal watcher. Daemon-scoped so they survive turn ends.
  _fork_tasks: set[asyncio.Task[None]] = set()
  _meeting_transcript_tasks: set[asyncio.Task[None]] = set()
  _pending_shell_contexts: list[str] = []

  def _meeting_prompt(
    msg: IncomingMessage, *, addressed: bool, explicit_only: bool = False,
  ) -> MeetingPrompt | None:
    original = msg.display_text if msg.display_text is not None else msg.text
    text = messages.strip_mentions_preserve_newlines(
      messages.strip_parent_quote(original),
      [msg], bot_open_id=bot_open_id,
    )
    # The request and its audio authorization come from a single actual
    # operator message. Fork routing has already consumed branch messages.
    return channel.meeting_request(
      msg, text, addressed=addressed,
      allow_voice=bool(operator_open_id and msg.sender_id == operator_open_id
                       and not msg.is_batch and coding_agent.supports_voice()),
      explicit_only=explicit_only,
    )

  def _queue_shell_context(context: str) -> None:
    _pending_shell_contexts.append(context)
    del _pending_shell_contexts[:-shell_command.MAX_PENDING_CONTEXTS]

  shell_manager = shell_command.ShellJobManager(
    channel,
    chat_id=chat_id,
    project_dir=project_dir,
    on_context=_queue_shell_context,
  )

  # /fork — isolated multi-turn sub-threads, each with its own SDK client and
  # its own writable snapshot of the project. The manager owns all fork
  # lifecycle + card rendering; the main loop only routes thread-scoped
  # messages to it (see fork-routing below) and spawns open/close tasks.
  async def _fork_notify(text: str) -> None:
    await _send_response(channel, chat_id, text, db)

  fork_mgr = ForkManager(
    channel, chat_id, _fork_notify,
    project_dir=project_dir,
    arm_watch=_arm_fork_watch,
    stop_watches=_watch_manager.stop_thread)

  def _spawn_fork(coro: Awaitable[None]) -> None:
    t = asyncio.create_task(coro)
    _fork_tasks.add(t)
    t.add_done_callback(_fork_tasks.discard)

  def _route_fork_message(msg: IncomingMessage) -> bool:
    """If `msg` lands in a live fork's sub-thread, act on it there and return
    True (concurrent with the main conversation). `/fork close` closes it;
    `/esc` stops its running turn; `/clear` resets THIS branch's conversation
    (never the main session); `/help` lists what works here; every other
    MAIN-chat command is refused with a pointer to the main chat — it would
    otherwise be sent to the branch model as prose. Branch messages never
    enter main-chat history and bypass the @mention requirement (being in the
    thread is intent enough)."""
    sess = fork_mgr.get(msg.thread_id)
    if sess is None:
      # A branch's Lark thread outlives the daemon that ran its model session.
      # If the thread still owns a branch with unmerged work, answer in the
      # thread (what happened + how to merge) instead of letting the message
      # fall into the MAIN conversation, which never saw it.
      dormant = fork_mgr.dormant_branch(msg.thread_id)
      if dormant is None:
        return False
      log.info("fork route: thread=%s has no live session (branch=%s)",
               msg.thread_id, dormant.branch)
      _spawn_fork(fork_mgr.notice_dormant(dormant))
      return True
    ftext = (msg.text or "").strip()
    if ftext:
      fp = messages.strip_parent_quote(
        messages.strip_mentions(ftext, [msg], bot_open_id=bot_open_id) or ftext)
      kind = commands.fork_thread_command(fp)
      if kind is not None:
        action, arg = kind
        if action == "close":
          _spawn_fork(fork_mgr.close(msg.thread_id))
        elif action == "merge":
          _spawn_fork(fork_mgr.merge(msg.thread_id, msg.message_id))
        elif action == "esc":
          # The interrupt is a separate task, so the follow-up is routed
          # right away; a late interrupt must not kill it — the manager
          # pins the interrupt to the turn that was running when the user
          # asked (`expect_seq`).
          _spawn_fork(
            fork_mgr.interrupt(msg.thread_id,
                               expect_seq=fork_mgr.active_turn(msg.thread_id)))
          if arg:
            fork_mgr.route(msg.thread_id, arg, message_id=msg.message_id, steer=False)
        elif action == "diff":
          if arg:
            _spawn_fork(fork_mgr.notice(msg.thread_id, "Usage: `/change`"))
          else:
            directory = sess.workspace.path if sess.workspace else sess.project_dir
            _spawn_fork(_send_diff(
              channel, chat_id, directory, msg.message_id, sess.root_msg_id))
        elif action == "help":
          _spawn_fork(
            fork_mgr.notice(msg.thread_id, commands.FORK_THREAD_HELP))
        elif action == "clear":
          # `clear` here means "forget THIS branch" — never the main session.
          # The manager waits for a running turn to finish instead of
          # interrupting it, so this must not block the main loop.
          _spawn_fork(fork_mgr.clear(msg.thread_id))
        else:  # refuse
          _spawn_fork(
            fork_mgr.notice(msg.thread_id, commands.fork_refusal(arg)))
        return True
      fork_mgr.route(msg.thread_id, fp, message_id=msg.message_id,
                     prompt_summary=_prompt_summary(msg, bot_open_id))
    return True
  # One-shot flag: prepend a pacing hint to the next user prompt after an
  # SDK timeout. Cleared after use or on /clear.
  _pending_pacing_hint = False
  # One-shot notice for the first turn after a restart, built from the
  # monitors a previous daemon left in the DB. A Monitor is a child process
  # of the CLI, so restarting the daemon kills it silently — the resumed
  # session still remembers arming it and would answer "还在盯着" from stale
  # context. Injected into the next prompt so the model knows the truth
  # without Nemo starting an unrequested turn.
  _pending_restart_notice = ""

  def _orphaned_monitors() -> str:
    """Text listing monitors a previous process left behind, '' if none."""
    try:
      stale = db.take_stale_monitors(chat_id)
    except Exception as e:
      log.warning("Could not read leftover monitors: %s", e)
      return ""
    if not stale:
      return ""
    log.info(
      "Armed %d monitor(s) died with the previous daemon — notifying on the "
      "next turn", len(stale))
    lines = [
      "【系统提示 · 与用户消息无关】上一个 Nemo 进程里挂的后台监控已经随着"
      "进程终止全部停止，现在没有任何监控在运行。之前挂的是：",
    ]
    for task_id, desc in stale:
      lines.append(f"- {desc or '(无描述)'} (task {task_id[:12]})")
    lines += [
      "",
      "回答用户时不要声称这些监控还在跑。默认不要重新挂；只有用户明确让你"
      "重新盯的时候才挂。",
    ]
    return "\n".join(lines)


  _pending_restart_notice = _orphaned_monitors()
  # Message id of the /model picker card awaiting a confirmation PATCH.
  # Set when a picker submit (model_switch:*) is accepted; the __model__
  # handler reads it after the switch lands and rewrites that card into
  # a locked "now on agent/model" state (dropdown + Submit removed) so
  # the picker can't be re-submitted with a now-stale model list.
  _pending_picker_msg_id = ""
  # Same role for the /agent picker — stored on form-submit, consumed by
  # the __agent__: handler after the switch lands (success or failure).
  _pending_agent_picker_msg_id = ""

  def handle_sig(_sig, _frame):
    nonlocal running
    running = False
    channel.push_back(IncomingMessage())

  signal.signal(signal.SIGINT, handle_sig)
  signal.signal(signal.SIGTERM, handle_sig)

  async def _refresh_resolved_model() -> None:
    nonlocal resolved_model
    resolved_model = await asyncio.to_thread(coding_agent.resolve_model, project_dir, model)
    ctx.model = _display_model(resolved_model, _endpoint_key, agent)

  async def _restart_client(resume: str = ""):
    nonlocal _active_effort_scope, _effort_picker
    scope = _effort_scope()
    if scope != _active_effort_scope:
      _effort_picker = None
      ctx.effort = await _restore_effort()
      _active_effort_scope = scope
    if not _watch_manager.live_ids():
      # The reconnect closes the CLI, and every Monitor the CLI spawned dies
      # with it. Forget the persisted rows too — otherwise the next daemon
      # start would announce watches that ended here, and a /clear is
      # supposed to leave the chat with nothing running. Daemon-owned
      # watches are NOT CLI children: they keep running across a reconnect,
      # so their cards and rows must survive it.
      try:
        db.clear_monitors(chat_id)
      except Exception as e:
        log.warning("Failed to clear recorded monitors: %s", e)
      _monitor_cards.clear()
    await coding_agent.reset(project_dir, model, resume=resume)

  async def _send_effort_picker(filter_text: str) -> None:
    nonlocal _effort_picker, backend_effort
    previous = _effort_tab_value(ctx.effort)
    options = await asyncio.to_thread(coding_agent.effort_options, project_dir, resolved_model)
    backend_effort = options
    shown = _effort_tab_value(ctx.effort)
    if previous != shown:
      await channel.update_status(ctx.model, "idle", agent, effort=shown)
    label = ctx.effort or (
      f"backend setting ({options.current})" if options.current else "backend setting"
    )
    summary = f"Reasoning effort: **{label}** · {ctx.agent} · `{ctx.model}`"
    levels = options.levels
    info = (
      "The backend's native effort levels are unavailable." if levels is None
      else "This model has fixed reasoning effort." if not levels
      else f"Catalog default: `{options.default}`." if options.default
      else ""
    )
    default_label = (
      f"Follow backend ({options.current})" if options.current
      else f"Follow backend (catalog: {options.default})" if options.default
      else "Follow backend"
    )
    choices = [(default_label, "default"),
               *((level, f"native:{level}") for level in levels or ())]
    if filter_text:
      needle = filter_text.casefold()
      choices = [pair for pair in choices if (needle in pair[0].casefold() or needle == pair[1])]
    if levels == () and not ctx.effort:
      await _send_response(channel, chat_id, f"{summary}\n\n{info}", db)
      return
    if not choices:
      detail = f"{info} " if info else ""
      await _send_response(channel, chat_id, f"{summary}\n\n{detail}No matching effort level.", db)
      return
    card = cards.build_effort_picker_card(choices, summary=summary, chat_id=chat_id, info=info)
    message_id = await channel.send_card(chat_id, card)
    db.record_sent(message_id, text="Reasoning Effort", chat_id=chat_id)
    _register_msg(message_id, chat_id)
    _effort_picker = (message_id, _effort_scope(), project_dir,
                      tuple(value for _, value in choices))

  async def _apply_effort_picker(reply: IncomingMessage, selected: str) -> None:
    nonlocal _effort_picker
    picker = _effort_picker
    if not picker or picker[:3] != (reply.message_id, _effort_scope(), project_dir):
      await _send_response(
        channel, chat_id, "This effort picker expired. Run `/effort` again.", db,
      )
      return
    if selected not in picker[3]:
      await _send_response(channel, chat_id, "Pick an effort level before submitting.", db)
      return
    _effort_picker = None
    level = selected.removeprefix("native:") if selected != "default" else ""
    changed = level != ctx.effort
    try:
      if changed:
        coding_agent.set_effort(level)
        await _restart_client(resume=_sdk_session_id)
      db.set_model_effort(chat_id, *_effort_scope(), level)
    except Exception as exc:
      if changed:
        coding_agent.set_effort(ctx.effort)
        try:
          await _restart_client(resume=_sdk_session_id)
        except Exception:
          log.exception("Could not restore the previous effort setting")
      await _send_response(channel, chat_id, f"Effort change failed: {exc}", db)
      return
    ctx.effort = level
    await channel.update_status(ctx.model, "idle", agent, effort=_effort_tab_value(level))
    shown = _effort_tab_value(level) or "following backend"
    content = f"Reasoning effort: **{shown}** · `{ctx.model}`"
    try:
      await channel.update_card(reply.message_id, {
        "schema": "2.0",
        "body": {"elements": [{"tag": "markdown", "content": content}]},
      })
    except Exception:
      await _send_response(channel, chat_id, content, db)

  def _is_own_message(mid: str) -> bool:
    """True iff `mid` was sent by this bot (recorded as direction='sent')."""
    row = db.lookup_parent_message(mid)
    return bool(row and row.get("direction") == "sent")

  # Load guest/coowner roles for authorization
  from .guests import get_member_roles
  _member_roles: dict[str, str] = {}
  try:
    _member_roles = get_member_roles(channel.token, chat_id)
  except Exception as e:
    log.warning("Failed to load member roles: %s", e)

  from .codex_upgrade import ACTION_PREFIX, CodexUpgradeMonitor, repair_guidance

  codex_upgrade = CodexUpgradeMonitor(channel, db, chat_id, lambda: agent == "codex")
  codex_upgrade_task = asyncio.create_task(codex_upgrade.run())

  diagnostic_tasks: set[asyncio.Task[None]] = set()

  async def _send_runtime_diagnostic(response: str) -> None:
    from .lifecycle import check_pypi_upgrade

    try:
      if response == "__version__":
        report, health = await asyncio.gather(
          asyncio.to_thread(commands.format_version_report),
          codex_upgrade.check(force=True))
      else:
        result, health = await asyncio.gather(
          asyncio.to_thread(check_pypi_upgrade), codex_upgrade.check(force=True))
        report = result.output

      diagnostic = health.report()
      if response == "__upgrade_check__" and health.state == "drift":
        diagnostic += "\n\n" + repair_guidance()
      await _send_response(channel, chat_id, f"{report}\n\n{diagnostic}", db)
    except Exception:
      log.warning("Runtime diagnostic failed", exc_info=True)

  async def _codex_upgrade_action(msg: IncomingMessage, action: str) -> None:
    if not monitor.is_privileged(msg.operator_id, operator_open_id, _member_roles):
      return
    try:
      text = await codex_upgrade.action(action.removeprefix(ACTION_PREFIX), msg.message_id)
      if text:
        channel.push_back(dataclasses.replace(
          msg, event_type="im.message.receive_v1", msg_type="text", text=text,
          sender_id=msg.operator_id, is_internal=True, action_value={},
          action_tag="", thread_id="",
        ))
    except Exception:
      log.warning("Codex upgrade card action failed", exc_info=True)

  # ---- Main loop: event-driven ----
  while running:
    try:
      # Per-iteration elapsed-clock state: armed when a turn starts, stopped
      # by the turn's final card. Declared here so every exit path of this
      # iteration (including the error handlers below) can reach them.
      _elapsed_clock = _ElapsedClock()
      elapsed_task: asyncio.Task[None] | None = None
      reply = await channel.receive(timeout=300)
      if reply is None:
        continue  # Timeout, keep waiting

      log.info("Event: type=%s chat=%s sender=%s text=%r",
               reply.event_type, reply.chat_id[:16] if reply.chat_id else "?",
               reply.sender_id[:16] if reply.sender_id else "?",
               reply.text[:60] if reply.text else "")

      # Skip card action events at top level (handled during turns)
      if reply.event_type == "card.action.trigger":
        if reply.action_value.get("action") == "shell_abort":
          job_id = str(reply.action_value.get("job_id", ""))
          if monitor.is_privileged(
              reply.operator_id, operator_open_id, _member_roles):
            await shell_manager.abort(job_id)
          else:
            log.info("Ignoring unauthorized shell abort by %s", reply.operator_id)
          continue
        action_str = str(reply.action_value.get("action", ""))
        if action_str.startswith(ACTION_PREFIX):
          await _codex_upgrade_action(reply, action_str)
          continue
        if action_str == "effort_picker_submit" or action_str.startswith("effort_switch:"):
          from .guests import is_authorized_sender
          if operator_open_id and not is_authorized_sender(
              reply.operator_id, operator_open_id, _member_roles):
            continue
          await _apply_effort_picker(reply, action_str.partition(":")[2])
          continue
        if action_str == "model_picker_submit":
          # Submit clicked but the dropdown was empty — Lark falls back
          # to the button's own action value when form_value carries no
          # selection. Tell the user instead of silently dropping it.
          await _send_response(
            channel, chat_id,
            "Pick a model from the dropdown before submitting.", db,
          )
          continue
        if action_str.startswith("model_switch:"):
          # `/model` picker form submitted. The select_static's value
          # carries the ``model_switch:<name>`` prefix; the relay passes
          # the single-field form_value through as the action string.
          model_name = action_str.split(":", 1)[1].strip()
          if not model_name:
            await _send_response(
              channel, chat_id,
              "Pick a model from the dropdown before submitting.", db,
            )
            continue
          from .guests import is_authorized_sender
          if operator_open_id and not is_authorized_sender(
              reply.operator_id, operator_open_id, _member_roles):
            log.info(
              "Ignoring unauthorized model picker submit by %s",
              reply.operator_id,
            )
            continue
          # Pre-validate against the CURRENT agent. A picker built under
          # one agent can be submitted after the user has since switched
          # agents (the card stays live until submitted), at which point
          # its model list is stale. Reject up front and lock the card to
          # an error state so the now-incompatible model never reaches
          # the switch logic — and the stale dropdown can't be retried.
          if not await asyncio.to_thread(is_model_compatible, agent, model_name, project_dir):
            await _lock_model_picker(
              channel, reply.message_id, agent=agent, model=ctx.model,
              ok=False, attempted=model_name,
              reason=(
                f"`{model_name}` isn't available for agent **{agent}** "
                f"(the picker may be from before an /agent switch)."
              ),
            )
            await _send_response(
              channel, chat_id,
              f"**{model_name}** isn't available for agent **{agent}**. "
              f"Run `/model` for the current list.",
              db,
            )
            continue
          # Compatible — synthesise an internal ``/model <name>`` so the
          # existing /model dispatch handles the real switch (preset
          # resolution, SDK restart, response card). is_internal=True
          # bypasses sender/mention filters since the click already came
          # from an authorized operator. Stash the picker card id so the
          # __model__ handler can lock it to a confirmation state once
          # the switch lands.
          _pending_picker_msg_id = reply.message_id
          synthetic = dataclasses.replace(
            reply,
            event_type="im.message.receive_v1",
            msg_type="text",
            text=f"/model {model_name}",
            sender_id=reply.operator_id or operator_open_id,
            is_internal=True,
            action_value={},
            action_tag="",
          )
          channel.push_back(synthetic)
          continue
        if action_str == "agent_picker_submit":
          # Same shape as model_picker_submit — Lark falls back to the
          # button's own action value when form_value carries no selection.
          await _send_response(
            channel, chat_id,
            "Pick an agent from the dropdown before submitting.", db,
          )
          continue
        if action_str.startswith("agent_switch:"):
          # `/agent` picker form submitted. The select_static's value carries
          # the ``agent_switch:<name>`` prefix; the relay passes the single-
          # field form_value through as the action string (same path as
          # model_switch).
          agent_name = action_str.split(":", 1)[1].strip()
          if not agent_name:
            await _send_response(
              channel, chat_id,
              "Pick an agent from the dropdown before submitting.", db,
            )
            continue
          from .guests import is_authorized_sender
          if operator_open_id and not is_authorized_sender(
              reply.operator_id, operator_open_id, _member_roles):
            log.info(
              "Ignoring unauthorized agent picker submit by %s",
              reply.operator_id,
            )
            continue
          if agent_name not in AGENT_KINDS:
            # Should be unreachable (the dropdown only offers valid kinds),
            # but defend in case the wire delivers something weird.
            await _lock_agent_picker(
              channel, reply.message_id, agent=agent, model=ctx.model,
              ok=False, attempted=agent_name,
              reason=f"Unknown agent `{agent_name}`.",
            )
            await _send_response(
              channel, chat_id,
              f"Unknown agent **{agent_name}**.", db,
            )
            continue
          if agent_name == agent:
            # No-op switch: lock the card to its confirmation state and tell
            # the user, instead of routing through the __agent__: handler
            # (which is skipped by commands.py when arg == ctx.agent and
            # would leave the picker live).
            await _lock_agent_picker(
              channel, reply.message_id, agent=agent, model=ctx.model, ok=True)
            await _send_response(
              channel, chat_id, f"Already on agent **{agent}**.", db)
            continue
          # Synthesise an internal ``/agent <name>`` so the existing /agent
          # dispatch handles the real switch (SDK rebuild, default-model
          # reset, context-note response). is_internal=True bypasses
          # sender/mention filters since the click already came from an
          # authorized operator. Stash the picker card id so the __agent__
          # handler can lock the card once the switch lands.
          _pending_agent_picker_msg_id = reply.message_id
          synthetic = dataclasses.replace(
            reply,
            event_type="im.message.receive_v1",
            msg_type="text",
            text=f"/agent {agent_name}",
            sender_id=reply.operator_id or operator_open_id,
            is_internal=True,
            action_value={},
            action_tag="",
          )
          channel.push_back(synthetic)
          continue
        if action_str.startswith("session_recall:"):
          # A `/session recall` picker row's Recall button was clicked. The
          # button value carries the ``session_recall:<uuid>`` discriminator.
          # Recall is read-only (it summarises a local transcript and injects
          # a turn) so — like the `/session recall <uuid>` text command — it
          # is NOT privilege-gated.
          session_uuid = action_str.split(":", 1)[1].strip()
          if session_uuid:
            # Lock the picker (collapse the session list to a confirmation),
            # then run the recall — the uuid came from our own card so it
            # resolves.
            await _lock_session_picker(
              channel, reply.message_id, uuid=session_uuid)
            err = await _handle_session_recall(
              channel, chat_id, project_dir, session_uuid, coding_agent, db)
            if err:
              await _send_response(channel, chat_id, err, db)
          continue
        if action_str.startswith("fork_stop:"):
          # Fork-scoped Stop button — interrupt that fork's in-flight turn
          # only (the main turn / other forks are untouched). Spawned so it
          # never blocks the loop.
          from .guests import is_authorized_sender
          if operator_open_id and not is_authorized_sender(
              reply.operator_id, operator_open_id, _member_roles):
            log.info("Ignoring unauthorized fork stop by %s", reply.operator_id)
            continue
          _spawn_fork(fork_mgr.interrupt(action_str.split(":", 1)[1]))
          continue
        if action_str.startswith(FORK_ACTION_PREFIXES):
          # Close confirmations and legacy merge/discard cards require the
          # same sender authorization as the fork's text commands.
          from .guests import is_authorized_sender
          if operator_open_id and not is_authorized_sender(
              reply.operator_id, operator_open_id, _member_roles):
            log.info("Ignoring unauthorized fork branch action by %s",
                     reply.operator_id)
            continue
          _spawn_fork(fork_mgr.branch_action(action_str, reply.message_id))
          continue
        if action_str.startswith(FORK_OPEN_PREFIX):
          # A `/forks` "▶ n" button: post into that branch's thread so the
          # thread becomes a tap target in the group.
          from .guests import is_authorized_sender
          if operator_open_id and not is_authorized_sender(
              reply.operator_id, operator_open_id, _member_roles):
            log.info("Ignoring unauthorized fork open by %s",
                     reply.operator_id)
            continue
          _spawn_fork(fork_mgr.thread_action(
            action_str, reply.message_id, operator_open_id=reply.operator_id))
          continue
        log.info("Ignoring card action outside turn: %s", reply.action_value)
        continue

      # Skip recall events at top level (handled during turns)
      if reply.event_type == "im.message.recalled_v1":
        continue

      if not _is_user_message_event(reply):
        log.info("Ignoring unsupported event outside turn: %s", reply.event_type)
        continue

      # Scope to this session's chat (WebSocket receives all chats)
      if reply.chat_id and reply.chat_id != chat_id:
        log.debug("Skipping: wrong chat %s (expected %s)", reply.chat_id, chat_id)
        continue

      if _ignore_user_sender(reply, bot_open_id, operator_open_id, _member_roles):
        continue

      # /fork sub-thread routing — a message inside a live fork's thread goes
      # to that fork (concurrent with the main conversation), never the main
      # session. Checked before need_mention since being in the thread is
      # intent enough; after auth so only authorized members drive a fork.
      if not reply.is_internal and _route_fork_message(reply):
        continue

      # Ordinary prompts require an @mention or a reply to Nemo in this mode.
      addressed = not (need_mention and bot_open_id and not reply.is_internal
                       and not messages.filter_bot_interactions(
                         [reply], bot_open_id, is_own_message=_is_own_message))
      text = reply.text.strip()
      user_message = messages.strip_mentions(text, [reply], bot_open_id=bot_open_id)
      # Topic replies carry an enriched quote after the user's own text.
      command_text = messages.strip_parent_quote(user_message)
      handled, response = await commands.dispatch_message(command_text, ctx, internal=reply.is_internal)
      _native_prompt = commands.native_prompt_command(command_text, agent)
      meeting_request = _meeting_prompt(reply, addressed=addressed)
      if (not addressed and meeting_request is None
          and not _accepts_without_mention(reply, handled, _native_prompt)):
        log.info("Skipping: need_mention on, not bot-directed "
                 "(event=%s parent=%s mentions=%s)",
                 reply.event_type,
                 reply.parent_id[:16] if reply.parent_id else "",
                 [m.get("id", "")[:10] for m in reply.mentions])
        continue

      if not text and meeting_request is None:
        log.debug("Skipping: empty text")
        continue

      meeting = await meeting_request() if meeting_request is not None else None
      if meeting_request is not None and meeting is None:
        continue  # repeated meeting event
      if meeting is not None and not user_message:
        user_message = meeting.text
      if not user_message:
        log.debug("Skipping: empty after stripping mentions")
        continue

      # Acknowledge receipt with THINKING reaction + persist to
      # messages table — but only for real user messages. Nemo-
      # synthesised internal messages (e.g. /session recall) have a
      # fabricated message_id that Lark would reject if we tried to
      # react to it, and their text is a system prompt to the agent,
      # not user-authored content that belongs in chat history.
      ack_msg_id = "" if reply.is_internal else reply.message_id
      ack_reaction_id = ""
      if not reply.is_internal:
        # A human is back in the loop — re-arm the idle auto-turn budget.
        _idle_budget.consecutive = 0
        ack_reaction_id = await channel.add_reaction(ack_msg_id, "THINKING")
        db.record_received(
          chat_id=chat_id, text=text,
          source_message_id=reply.message_id,
          message_time=reply.create_time,
        )

      async def _clear_ack():
        nonlocal ack_reaction_id
        if ack_reaction_id and ack_msg_id:
          await channel.remove_reaction(ack_msg_id, ack_reaction_id)
          ack_reaction_id = ""

      if handled:
        if response == "__clear__":
          # Snapshot the active session id BEFORE clearing so /undo-clear
          # can restore it, then drop BOTH copies: the in-memory one (so a
          # /model or /effort right after /clear doesn't resume the cleared
          # transcript) and the persisted one (so a /restart before the next
          # turn doesn't either). The resume id is otherwise only rewritten
          # when a turn completes — see _persist_cleared_session.
          _prev_sdk_session_id = _sdk_session_id
          _sdk_session_id = ""
          _persist_cleared_session(db, chat_id, agent, _endpoint_key)
          t = datetime.datetime.now().strftime("%H:%M")
          card = cards.build_card("🔄 Session Cleared",
                                  body=f"Context reset at {t}.", color="orange")
          msg_id = await channel.send_card(chat_id, card)
          db.record_sent(msg_id, text="Session Cleared", chat_id=chat_id)
          _register_msg(msg_id, chat_id)
          log.info("Session cleared card sent: %s (saved prev=%s)",
                   msg_id,
                   _prev_sdk_session_id[:8] if _prev_sdk_session_id else "none")
          ctx.clear_context_usage()
          await _restart_client()
          _pending_pacing_hint = False
        elif response == "__undo_clear__":
          if not _prev_sdk_session_id:
            await _send_response(
              channel, chat_id,
              "Nothing to undo — no `/clear` recorded since this daemon started.",
              db,
            )
          else:
            restored = _prev_sdk_session_id
            _sdk_session_id = restored
            db.set_sdk_session_id(chat_id, restored, agent, _endpoint_key)
            log.info("Restoring SDK session %s after /undo-clear", restored[:8])
            await _restart_client(resume=restored)
            await _send_response(
              channel, chat_id,
              f"↩️ Restored session `{restored[:8]}`. "
              f"The next message continues that conversation.",
              db,
            )
            # Single-shot: clear so a second /undo-clear errors out.
            _prev_sdk_session_id = ""
        elif response == "__esc__" or (response and response.startswith("__esc__:")):
          # `/esc <text>`: between turns there's nothing to cancel, but
          # the user expects `<text>` to run next — push it back as a
          # fresh message so the loop picks it up on the next iteration.
          if response.startswith("__esc__:"):
            follow_up = response.split(":", 1)[1]
            channel.push_back(_command_follow_up(reply, follow_up))
        elif response and response.startswith("__queue__:"):
          # Between turns, /queue is just a clean way to strip the command
          # prefix before the next normal turn. During turns it is handled in
          # the signal watcher and deliberately bypasses steering.
          follow_up = response.split(":", 1)[1]
          if follow_up:
            channel.push_back(_command_follow_up(reply, follow_up))
        elif response and response.startswith("__model_picker__"):
          # `/model [filter]` — send the interactive picker card, with the
          # dropdown narrowed to models matching the filter when one was
          # given. The actual model switch happens later when the user
          # submits the form (routed through the model_switch:<name> card
          # action handler at the top of this loop).
          await _send_model_picker(
            channel, chat_id, project_dir, ctx, db,
            filter_text=response.partition(":")[2].strip(),
          )
        elif response == "__agent_picker__":
          # `/agent` (no args) — same shape as the model picker, routed
          # through agent_switch:<name> on submit.
          await _send_agent_picker(channel, chat_id, ctx, db)
        elif response == "__session_picker__":
          # `/session recall` (no uuid) — one Recall button per past
          # session; the recall fires when a button is clicked
          # (session_recall:<uuid> card action handled at the top of this loop).
          await _send_session_picker(
            channel, chat_id, project_dir, db, _sdk_session_id)
        elif response and response.startswith("__model__:"):
          new_model = response.split(":", 1)[1]
          # Resolve against the preset registry first. A preset name
          # expands to (endpoint, remote model id) — switching to one
          # also flips the SDK env vars on the next reconnect, so the
          # daemon can move between e.g. claude-opus-4-7 (real
          # Anthropic) and deepseek-v4-pro (DeepSeek's Anthropic
          # endpoint) on the same chat without restart.
          from .presets import resolve_preset
          preset = resolve_preset(new_model) if agent != "doubao" else None
          if preset is not None:
            if not preset.supports(agent):
              await _send_response(
                channel, chat_id,
                f"Model **{new_model}** has no endpoint for "
                f"agent **{agent}**.",
                db,
              )
              await _lock_model_picker(
                channel, _pending_picker_msg_id,
                agent=agent, model=ctx.model, ok=False, attempted=new_model,
                reason=f"Preset **{new_model}** has no endpoint for "
                       f"agent **{agent}**.")
              _pending_picker_msg_id = ""
              await _clear_ack()
              continue
            if preset.api_key_env and not os.environ.get(preset.api_key_env):
              await _send_response(
                channel, chat_id,
                f"Preset **{new_model}** requires `${preset.api_key_env}` "
                f"in the daemon's environment.",
                db,
              )
              await _lock_model_picker(
                channel, _pending_picker_msg_id,
                agent=agent, model=ctx.model,
              ok=False, attempted=new_model,
                reason=f"Preset **{new_model}** needs "
                       f"`${preset.api_key_env}` in the daemon env.")
              _pending_picker_msg_id = ""
              await _clear_ack()
              continue
            old_endpoint_key = _endpoint_key
            new_endpoint = preset.endpoint_for(agent)
            coding_agent.set_endpoint(new_endpoint)
            switched_to = preset.remote_for(agent)
            # Each upstream endpoint (preset vs default) keeps its own
            # SDK session so we never replay one vendor's signed
            # ``thinking`` blocks against another vendor's API. Key by
            # the upstream URL — same URL = same signing authority =
            # safe to share a session across e.g. opus↔sonnet (both at
            # api.anthropic.com) or two DeepSeek model variants.
            _endpoint_key = new_endpoint.base_url
            _sdk_session_id = db.get_sdk_session_id(
              chat_id, agent, _endpoint_key)
            log.info("Model switch to preset %s → %s (endpoint=%s resume=%s)",
                     preset.name, switched_to, _endpoint_key,
                     _sdk_session_id[:8] if _sdk_session_id else "none")
            model = switched_to
            await _refresh_resolved_model()
            await _restart_client(resume=_sdk_session_id)
            await channel.update_status(
              ctx.model, "idle", agent, effort=_effort_tab_value(ctx.effort))
            note = _endpoint_change_note(
              old_endpoint_key, _endpoint_key, _sdk_session_id)
            await _send_response(
              channel, chat_id,
              f"Model switched to preset **{preset.name}** "
              f"(remote: `{switched_to}`).{note}",
              db,
            )
            await _lock_model_picker(
              channel, _pending_picker_msg_id,
              agent=agent, model=ctx.model)
            _pending_picker_msg_id = ""
            continue
          if not await asyncio.to_thread(is_model_compatible, agent, new_model, project_dir):
            await _send_response(
              channel,
              chat_id,
              f"Model **{new_model}** is not supported by agent **{agent}**.",
              db,
            )
            await _lock_model_picker(
              channel, _pending_picker_msg_id,
              agent=agent, model=ctx.model,
              ok=False, attempted=new_model,
              reason=f"`{new_model}` isn't available for agent **{agent}**.")
            _pending_picker_msg_id = ""
            await _clear_ack()
            continue
          # Plain model swap. Clear any preset endpoint that was active
          # so we go back to the agent's default auth path. The
          # default endpoint has its own SDK session — fetch it instead
          # of replaying the preset endpoint's transcript whose
          # ``thinking`` blocks would 400 against real Anthropic.
          old_endpoint_key = _endpoint_key
          old_model, old_resolved_model, old_effort = model, resolved_model, ctx.effort
          old_scope, old_options = _active_effort_scope, backend_effort
          coding_agent.set_endpoint(EndpointConfig())
          _endpoint_key = ""
          _sdk_session_id = db.get_sdk_session_id(
            chat_id, agent, _endpoint_key)
          model = new_model
          await _refresh_resolved_model()
          log.info("Model switch to %s (endpoint=default resume=%s)",
                   model, _sdk_session_id[:8] if _sdk_session_id else "none")
          try:
            await _restart_client(resume=_sdk_session_id)
          except Exception as exc:
            if agent != "doubao":
              raise
            log.exception("Could not switch Doubao to model %s", new_model)
            model, resolved_model, ctx.effort = old_model, old_resolved_model, old_effort
            _active_effort_scope, backend_effort = old_scope, old_options
            ctx.model = _display_model(resolved_model, _endpoint_key, agent)
            coding_agent.set_effort(old_effort)
            try:
              await coding_agent.reset(project_dir, model, resume=_sdk_session_id)
            except Exception:
              log.exception("Could not restore the previous Doubao model")
            await _send_response(channel, chat_id, f"Model switch to **{new_model}** failed. {exc}", db)
            await _lock_model_picker(
              channel, _pending_picker_msg_id, agent=agent, model=ctx.model, ok=False,
              attempted=new_model, reason=str(exc),
            )
            _pending_picker_msg_id = ""
            await _clear_ack()
            continue
          await channel.update_status(
            ctx.model, "idle", agent, effort=_effort_tab_value(ctx.effort))
          note = _endpoint_change_note(
            old_endpoint_key, _endpoint_key, _sdk_session_id)
          await _send_response(
            channel, chat_id,
            f"Model switched to **{ctx.model}**.{note}", db,
          )
          await _lock_model_picker(
            channel, _pending_picker_msg_id,
            agent=agent, model=ctx.model)
          _pending_picker_msg_id = ""
        elif response and response.startswith("__agent__:"):
          # Format: "__agent__:<name>:<default_model>"
          _, new_agent, default_model = response.split(":", 2)
          try:
            new_resume = db.get_sdk_session_id(chat_id, new_agent, "")
            new_endpoint = EndpointConfig()
            replacement = build_coding_agent(
              new_agent, credentials, chat_id, db, channel,  # type: ignore[arg-type]
              permission_mode=permission_mode, system_prompt=system_prompt, endpoint=new_endpoint,
            )
            new_model = await asyncio.to_thread(replacement.resolve_model, project_dir, default_model)
            new_scope = (new_agent, replacement.effort_endpoint(), new_model)
            new_effort, new_backend_effort = await _configure_effort(replacement, new_scope, default_model)
            replacement.set_idle_notifier(
              _idle_notifier_for(
                channel, chat_id, _idle_budget, _idle_send_tasks, main_loop_ref,
                _monitor_cards, db.clear_monitor, _announce_started_on_loop))
            replacement.set_watch_armer(_arm_watch, main_loop_ref)
            await _start_replacement_agent(coding_agent, replacement, project_dir, default_model, new_resume)
          except Exception as exc:
            log.exception("Failed to start %s agent", new_agent)
            await _send_response(
              channel, chat_id, f"Agent switch to **{new_agent}** failed.\n\n{exc}\n\n"
              f"Current agent: **{agent}**.", db,
            )
            await _lock_agent_picker(
              channel, _pending_agent_picker_msg_id,
              agent=agent, model=ctx.model, ok=False, attempted=new_agent,
              reason=f"Starting **{new_agent}** failed: {exc}")
            _pending_agent_picker_msg_id = ""
            await _clear_ack()
            continue
          coding_agent = replacement
          agent = new_agent  # type: ignore[assignment]
          model, resolved_model = default_model, new_model
          endpoint, _endpoint_key = new_endpoint, ""
          _sdk_session_id = new_resume
          ctx.agent = agent
          ctx.model = _display_model(resolved_model, _endpoint_key, agent)
          ctx.effort, backend_effort = new_effort, new_backend_effort
          _effort_picker, _active_effort_scope = None, new_scope
          log.info("Switched to %s (model=%s, resume=%s)", agent, model, _sdk_session_id[:8] or "none")
          await channel.update_status(
            ctx.model, "idle", agent, effort=_effort_tab_value(ctx.effort))
          codex_upgrade.wake()
          # Tell the user explicitly what happened to their context.
          # Each agent keeps its own session id (per-agent DB columns),
          # so the new agent either resumes its OWN prior history on
          # this chat or starts fresh — it never sees the previous
          # agent's transcript. Without this note users hit "the bot
          # forgot what we just talked about" surprises.
          if _sdk_session_id:
            context_note = (
              f"Resuming **{agent}**'s prior conversation on this "
              f"chat (session `{_sdk_session_id[:8]}`). It does not "
              f"see what other agents said here."
            )
          else:
            context_note = (
              f"Fresh **{agent}** conversation — no prior history "
              f"on this chat. Other agents' transcripts are kept "
              f"separately and reachable by switching back."
            )
          await _send_response(
            channel, chat_id,
            f"Switched to agent **{agent}** "
            f"(default model `{ctx.model}`). {context_note} "
            f"Use `/model` to pick a different one.",
            db,
          )
          await _lock_agent_picker(
            channel, _pending_agent_picker_msg_id,
            agent=agent, model=ctx.model, ok=True)
          _pending_agent_picker_msg_id = ""
        elif response and response.startswith("__effort_picker__:"):
          await _send_effort_picker(response.partition(":")[2])
        elif response and response.startswith("__cd__:"):
          new_dir = response.split(":", 1)[1]
          project_dir = new_dir
          ctx.project_dir = project_dir
          shell_manager.set_project_dir(project_dir)
          _effort_picker = None
          await _refresh_resolved_model()
          await _restart_client()
          await channel.update_status(ctx.model, "idle", agent, effort=_effort_tab_value(ctx.effort))
          await channel.update_workspace_tag(project_dir)
          await _send_response(channel, chat_id, f"Working directory: **{project_dir}**", db)
        elif response and response.startswith("__forward__:"):
          # Forward a CLI-native slash command (/compact, /usage) to the agent's
          # underlying CLI and post its rendered result. Only claude-cli
          # implements forward_native_command; others returned a static reply
          # above and never reach this branch.
          native_cmd = response.split(":", 1)[1]
          try:
            result = await coding_agent.forward_native_command(native_cmd)
          except Exception as exc:
            log.warning("forward_native_command(%s) raised: %s", native_cmd, exc)
            result = ""
          await _send_response(
            channel, chat_id,
            result.strip() or f"`{native_cmd}` produced no output.", db)
        elif response == "__autoapprove_toggle__":
          sess = db.get_session(session_id) or {}
          enabled = not bool(sess.get("autoapprove"))
          db.set_autoapprove(chat_id, enabled)
          await _send_response(
            channel, chat_id,
            f"Auto-approve **{'enabled' if enabled else 'disabled'}**.", db)
        elif response and response.startswith("__autoapprove__:"):
          enabled = response.endswith(":on")
          db.set_autoapprove(chat_id, enabled)
          await _send_response(
            channel, chat_id,
            f"Auto-approve **{'enabled' if enabled else 'disabled'}**.", db)
        elif response == "__autoesc_toggle__":
          autoesc = not autoesc
          db.set_autoesc(chat_id, autoesc)
          await _send_response(
            channel, chat_id,
            f"Auto-esc **{'on' if autoesc else 'off'}** "
            f"— new messages {'will' if autoesc else 'will not'} "
            f"cancel the running turn.", db)
        elif response and response.startswith("__autoesc__:"):
          autoesc = response.endswith(":on")
          db.set_autoesc(chat_id, autoesc)
          await _send_response(
            channel, chat_id,
            f"Auto-esc **{'on' if autoesc else 'off'}** "
            f"— new messages {'will' if autoesc else 'will not'} "
            f"cancel the running turn.", db)
        elif response == "__mention_toggle__":
          need_mention = not need_mention
          _gc = gcfg.load_config(channel.token, chat_id)
          _gc["need_mention"] = need_mention
          gcfg.save_config(channel.token, chat_id, _gc)
          await _send_response(
            channel, chat_id,
            f"@mention requirement **{'on' if need_mention else 'off'}**.", db)
        elif response and response.startswith("__mention__:"):
          need_mention = response.endswith(":on")
          _gc = gcfg.load_config(channel.token, chat_id)
          _gc["need_mention"] = need_mention
          gcfg.save_config(channel.token, chat_id, _gc)
          await _send_response(
            channel, chat_id,
            f"@mention requirement **{'on' if need_mention else 'off'}**.", db)
        elif response == "__norm_list__":
          from .norms import get_norms, format_norms_prompt
          norms = get_norms(channel.token, chat_id)
          if norms:
            lines = [f"**Group Norms**\n"]
            for name, text in norms.items():
              lines.append(f"- **{name}**: {text}")
            await _send_response(channel, chat_id, "\n".join(lines), db)
          else:
            await _send_response(channel, chat_id, "No norms configured.", db)
        elif response and response.startswith("__norm_add__:"):
          from .norms import add_norm
          _, rest = response.split(":", 1)
          name, text = rest.split(":", 1)
          add_norm(channel.token, chat_id, name, text)
          await _send_response(channel, chat_id, f"Norm **{name}** added.", db)
        elif response and response.startswith("__norm_remove__:"):
          from .norms import remove_norm
          name = response.split(":", 1)[1]
          if remove_norm(channel.token, chat_id, name):
            await _send_response(channel, chat_id, f"Norm **{name}** removed.", db)
          else:
            await _send_response(channel, chat_id, f"Norm **{name}** not found.", db)
        elif response == "__guest_list__":
          from .guests import list_guests
          guests = list_guests(channel.token, chat_id)
          if guests:
            lines = ["**Guests**\n"]
            for g in guests:
              role = g.get("role", "guest")
              name = g.get("name", g.get("open_id", "?")[:16])
              lines.append(f"- **{name}** ({role})")
            await _send_response(channel, chat_id, "\n".join(lines), db)
          else:
            await _send_response(channel, chat_id, "No guests configured.", db)
        elif response and response.startswith("__guest_add_all__:"):
          from .guests import add_guest
          role = response.split(":", 1)[1]
          added: list[str] = []
          try:
            members = await channel.get_chat_members(chat_id)
            for m in members:
              mid = str(m.get("member_id", ""))
              mname = str(m.get("name", "")) or mid[:16]
              if not mid:
                continue
              if mid == operator_open_id:
                continue  # skip the owner/operator
              if mid == bot_open_id:
                continue  # skip the bot
              add_guest(channel.token, chat_id, mid, name=mname, role=role)
              added.append(mname)
            _member_roles = get_member_roles(channel.token, chat_id)
          except Exception as e:
            log.warning("Failed to batch-add guests: %s", e)
            await _send_response(channel, chat_id, f"Batch add failed: {e}", db)
          if added:
            lines = [f"Added **{len(added)}** members as **{role}**:"]
            lines.extend(f"- {n}" for n in added)
            await _send_response(channel, chat_id, "\n".join(lines), db)
          else:
            await _send_response(channel, chat_id, "No members to add.", db)
        elif response and response.startswith("__guest_add__:"):
          from .guests import add_guest
          _, rest = response.split(":", 1)
          role, name = rest.split(":", 1)
          # Resolve name to open_id by searching chat members
          open_id = ""
          try:
            members = await channel.get_chat_members(chat_id)
            for m in members:
              mname = str(m.get("name", ""))
              if mname.lower() == name.lower():
                open_id = str(m.get("member_id", ""))
                name = mname  # Use canonical name
                break
          except Exception as e:
            log.warning("Failed to get chat members for guest add: %s", e)
          if open_id:
            add_guest(channel.token, chat_id, open_id, name=name, role=role)
            _member_roles = get_member_roles(channel.token, chat_id)
            await _send_response(channel, chat_id, f"Added **{name}** as **{role}**.", db)
          else:
            await _send_response(channel, chat_id, f"Could not find **{name}** in this group.", db)
        elif response and response.startswith("__guest_remove__:"):
          from .guests import remove_guest, list_guests as _lg
          name = response.split(":", 1)[1]
          # Find open_id by name
          guests = _lg(channel.token, chat_id)
          target = next((g for g in guests if g.get("name", "").lower() == name.lower()), None)
          if target:
            remove_guest(channel.token, chat_id, target["open_id"])
            _member_roles = get_member_roles(channel.token, chat_id)
            await _send_response(channel, chat_id, f"Removed **{name}**.", db)
          else:
            await _send_response(channel, chat_id, f"Guest **{name}** not found.", db)
        elif response and response.startswith("__name__:"):
          new_name = response.split(":", 1)[1]
          try:
            from .lark import api as lark_api
            lark_api.update_chat_info(channel.token, chat_id, {"name": new_name})
            await _send_response(channel, chat_id, f"Renamed to **{new_name}**.", db)
          except Exception as e:
            await _send_response(channel, chat_id, f"Rename failed: {e}", db)
        elif response == "__diag__":
          await _handle_diag(channel, chat_id, project_dir, db)
        elif response == "__restart__":
          # A live branch is an SDK subprocess + an in-memory session of THIS
          # process: restarting commits its work to the branch but ends the
          # thread, whose later messages would fall through to the main chat
          # (looks like "the fork stopped answering"). Refuse until closed.
          live = fork_mgr.branch_labels()
          if live:
            await _send_response(
              channel, chat_id,
              commands.fork_guard_text("/restart", live), db)
            await _clear_ack()
            continue
          from .lifecycle import RestartSpec, is_supervised, spawn_lifecycle_helper

          if is_supervised():
            # A supervisor (launchd KeepAlive, systemd, …) respawns us on
            # exit. Spawning our own replacement here would race it — two
            # daemons boot, fight over the group claim / pid file, and the
            # user sees two start cards. Just exit and let the supervisor
            # restart us with its own args.
            await _send_response(
              channel, chat_id,
              "Restarting Nemo — an external supervisor will respawn me.",
              db,
            )
            running = False
            await _clear_ack()
            break

          spec = RestartSpec(
            chat_id=chat_id,
            project_dir=project_dir,
            agent=agent,
            model=_restart_model_arg(model, _endpoint_key, agent),
            permission_mode=permission_mode,
            effort=ctx.effort,
          )
          try:
            log_path = spawn_lifecycle_helper(spec)
          except Exception as exc:
            log.error("Failed to spawn restart helper: %s", exc, exc_info=True)
            await _send_response(
              channel, chat_id,
              f"Restart failed before handoff: `{exc}`.",
              db,
            )
            await _clear_ack()
            continue
          await _send_response(
            channel, chat_id,
            f"Restarting Nemo. Lifecycle log: `{log_path}`",
            db,
          )
          running = False
          await _clear_ack()
          break
        elif response == "__upgrade__":
          # `/upgrade` ends in a restart, so it is blocked by the same guard.
          live = fork_mgr.branch_labels()
          if live:
            await _send_response(
              channel, chat_id,
              commands.fork_guard_text("/upgrade", live), db)
            await _clear_ack()
            continue
          from .lifecycle import (
            RestartSpec, is_editable_install, is_supervised, run_pipx_upgrade,
            spawn_lifecycle_helper,
          )

          if is_editable_install():
            await _send_response(
              channel, chat_id,
              "Current install is editable. Update the source checkout, then "
              "use `/restart` to reload Nemo.",
              db,
            )
            await _clear_ack()
            continue
          await _send_response(
            channel, chat_id,
            "Running `pipx upgrade captain-nemo`...",
            db,
          )
          result = await asyncio.to_thread(run_pipx_upgrade)
          if result.returncode != 0:
            output = result.output.strip()[-1500:] or "no output"
            await _send_response(
              channel, chat_id,
              "Upgrade failed; current daemon is still running.\n\n"
              f"```\n{output}\n```",
              db,
            )
            await _clear_ack()
            continue
          if is_supervised():
            # Upgrade installed the new version; a supervisor (launchd
            # KeepAlive, …) respawns us on exit with the freshly upgraded
            # binary. Spawning our own helper would race it — just exit.
            await _send_response(
              channel, chat_id,
              "Upgrade succeeded. Restarting Nemo — an external supervisor "
              "will respawn me.",
              db,
            )
            running = False
            await _clear_ack()
            break
          spec = RestartSpec(
            chat_id=chat_id,
            project_dir=project_dir,
            agent=agent,
            model=_restart_model_arg(model, _endpoint_key, agent),
            permission_mode=permission_mode,
            effort=ctx.effort,
          )
          try:
            log_path = spawn_lifecycle_helper(spec)
          except Exception as exc:
            log.error("Upgrade succeeded but restart helper failed: %s",
                      exc, exc_info=True)
            await _send_response(
              channel, chat_id,
              "Upgrade succeeded, but restart handoff failed. "
              f"Start Nemo manually. Error: `{exc}`",
              db,
            )
            await _clear_ack()
            continue
          await _send_response(
            channel, chat_id,
            f"Upgrade succeeded. Restarting Nemo. Lifecycle log: `{log_path}`",
            db,
          )
          running = False
          await _clear_ack()
          break
        elif response in ("__version__", "__upgrade_check__"):
          await _send_runtime_diagnostic(response)
          await _clear_ack()
          continue
        elif response and response.startswith("__btw__:"):
          # Fire-and-forget: a side question must never block the main
          # loop (it can take many seconds) and its failures must never
          # reach main_loop. _handle_btw self-contains all errors.
          _idle_btw = asyncio.create_task(
            _handle_btw(
              channel, chat_id, coding_agent,
              _sdk_session_id, response.split(":", 1)[1]))
          _btw_tasks.add(_idle_btw)
          _idle_btw.add_done_callback(_btw_tasks.discard)
        elif response and response.startswith(commands.FORK_DISPATCH_PREFIXES):
          # Fire-and-forget: opening a branch starts a separate SDK subprocess
          # (seconds) and must not block the main loop. ForkManager.open is
          # self-contained — it posts its own decline/status messages.
          kind, fork_prompt = response.split(":", 1)
          writable, fresh, isolated = commands.parse_fork_kind(kind)
          _spawn_fork(fork_mgr.open(
            main_agent=coding_agent, anchor_msg_id=reply.message_id,
            parent_sid=_sdk_session_id, project_dir=project_dir,
            model=model, prompt=fork_prompt,
            writable=writable, fresh=fresh, isolated=isolated))
        elif response == "__fork_close__":
          # A live branch intercepts close before dispatch, so reaching here
          # means the main chat — or a thread whose branch already ended. The
          # wording differs: the old fixed text told people standing IN a dead
          # thread to send it "inside the branch's thread".
          await _send_response(
            channel, chat_id,
            commands.close_outside_branch_text(reply.thread_id), db)
        elif response == "__diff__":
          await _dispatch_diff(channel, chat_id, project_dir, reply.message_id)
        elif response == "__forks__":
          await _send_forks_listing(channel, chat_id, fork_mgr, db)
        elif response == "__session_list__":
          await _handle_session_list(
            channel, chat_id, project_dir, db, _sdk_session_id)
        elif response and response.startswith("__session_info__:"):
          target = response.split(":", 1)[1]
          await _handle_session_info(
            channel, chat_id, project_dir, target, _sdk_session_id, db)
        elif response and response.startswith("__session_recall__:"):
          target = response.split(":", 1)[1]
          # Recall summarises the past session (digest sub-session, or the
          # agent reads it inline) and injects the result as a synthetic
          # user message processed on the next turn — no SDK resume (would
          # 400 across endpoints, see the per-endpoint isolation comment in
          # db.py). Sends its own progress ack; returns only error text.
          err = await _handle_session_recall(
            channel, chat_id, project_dir, target, coding_agent, db,
            _sdk_session_id)
          if err:
            await _send_response(channel, chat_id, err, db)
        elif response and response.startswith("__session_rm__:"):
          target = response.split(":", 1)[1]
          await _handle_session_rm(channel, chat_id, project_dir, target, db)
        elif response and response.startswith("__session_purge__:"):
          target = response.split(":", 1)[1]
          await _handle_session_purge(
            channel, chat_id, project_dir, target, _sdk_session_id, db)
        elif response in ("__exit__", "__dissolve__"):
          # Stopping the daemon ends every branch with it (see __restart__).
          live = fork_mgr.branch_labels()
          if live:
            name = "/exit" if response == "__exit__" else "/dissolve"
            await _send_response(
              channel, chat_id, commands.fork_guard_text(name, live), db)
            await _clear_ack()
            continue
          if response == "__exit__":
            end_card = cards.build_card("Nemo — Stopped", body="Agent stopped.", color="blue")
            await channel.send_card(chat_id, end_card)
            running = False
            break
          end_card = cards.build_card("Nemo — Dissolved", body="Agent stopped. Group will be dissolved.", color="red")
          await channel.send_card(chat_id, end_card)
          _dissolve_on_exit = True
          running = False
          break
        elif response:
          await _send_response(channel, chat_id, response, db)
        await _clear_ack()
        continue

      # An adapter-native slash command (/compact on the claude SDK agent)
      # must reach the CLI verbatim as its own turn prompt — no parent-quote
      # tail, shell context, pacing hint or restart notice prepended (any
      # prefix would make the CLI treat it as prose instead of a local
      # command).
      if _native_prompt is not None:
        user_message = _native_prompt

      shell_shortcut = shell_command.parse_shell_shortcut(
        messages.strip_parent_quote(
          messages.strip_mentions_preserve_newlines(
            text, [reply], bot_open_id=bot_open_id)))
      if shell_shortcut is not None:
        response_text = await shell_manager.start(shell_shortcut)
        log.info("Shell shortcut handled: %s", response_text)
        if response_text:
          await _send_response(channel, chat_id, response_text, db)
        await _clear_ack()
        continue

      # --- Run SDK turn ---
      if meeting is not None:
        user_message = meeting.text
      log.info("Processing: %s", user_message[:80])
      ctx.msg_count += 1

      # Turn state
      _turn_card_id: str | None = None
      # The EFFECTIVE handle to this turn's working card: message_id always,
      # card_id only when the channel hosts it as a CardKit entity. The
      # channel may replace a card (degraded entity, genuine 403), returning
      # a new handle — so this, not the first id, is what later updates use.
      _turn_card_ref: CardRef | None = None
      _turn_card_segments: list[_TurnCardSegment] = []
      _turn_active_start = 0
      _turn_steps: list[cards.ThinkingStep] = []
      # Stage C live reveal: the answer text that has ACTUALLY arrived this
      # turn, plus the send watermark/throttle. The state machine is shared
      # with a /fork branch (``turn_cards.LiveAnswer``) so the two renderers
      # cannot drift; only the paint callback differs. Nothing is ever paced
      # or padded: no deltas → no reveal, and the answer lands whole with
      # Done (exactly as it arrived).
      _turn_live = turn_cards.LiveAnswer()
      _turn_prompt_summary = _prompt_summary(reply, bot_open_id)
      # What the preview shows right now: the answer text as it
      # streams, or — while the model is still reasoning — a grey tail of the
      # newest thinking block (cards.thinking_preview). The answer stream, the
      # thinking events and the elapsed clock all write through this one
      # value, so a long reasoning stretch never leaves the line frozen on an
      # old narration while the Thinking panel grows. The CURRENT TOOL is
      # deliberately not a writer: it already owns the status line beneath
      # (``_turn_status``), and repeating it here would print the same command
      # twice on the card. This line is the model's newest WORDS; the status
      # line is what it is DOING.
      _turn_preview = ""
      _turn_start = time.time()
      _turn_saw_tool = False
      _turn_current_tool = ""
      # The tool shown in the status banner RIGHT NOW ("" once the turn moves
      # on to thinking/answering). Distinct from ``_turn_current_tool`` (the
      # last tool the turn ever used, which an interrupt card keeps showing):
      # the elapsed clock repaints the status every second, so both writers
      # must agree on this line or the tool banner flickers — and a stale tool
      # would reappear a second after an answer event removed it.
      _turn_status_tool = ""
      _turn_interrupt_phase: str | None = None
      _working_card_in_flight = False
      _meeting_controls: cards.MeetingControls | None = None
      # Latest rendered rate-limit notice for this turn. Persists on the
      # working card and is appended to the timeout error if the turn dies.
      _turn_rate_limit_notice = ""
      # Latest rendered compact-notice banner for this turn. Set when the
      # SDK fires PreCompact (CompactStartedEvent) and replaced with the
      # post-fact summary on CompactNoticeEvent. Lives outside the
      # collapsible thinking panel so a 10–60s silent compaction is
      # explained as it happens rather than buried after the user expands
      # thinking.
      _turn_compact_notice = ""
      # Live "what's happening now" banner for a silent pre-first-token
      # stretch (currently: a recall turn reading the past transcript).
      # Set up front before the SDK starts streaming and cleared on the
      # first real progress event so it doesn't linger as stale.
      _turn_status_notice = ""
      # When the working card was last PATCHed purely from a progress event
      # (monotonic). Used to coalesce progress refreshes — see
      # CARDKIT_PROGRESS_MIN_INTERVAL.
      _last_progress_patch = 0.0

      async def _update_interrupt_card(phase: str) -> None:
        nonlocal _turn_card_id, _turn_card_ref, _turn_interrupt_phase
        _turn_interrupt_phase = phase
        if phase == "stopping" and not _turn_card_ref and _working_card_in_flight:
          # A working card may still be in flight. Finalize it after the
          # adapter drains callbacks, or create the stopped card then.
          return
        try:
          card = cards.build_turn_card(
            phase,
            steps=_turn_steps[_turn_active_start:],
            current_tool=_turn_current_tool,
            elapsed=int(time.time() - _turn_start),
            rate_limit_notice=_turn_rate_limit_notice,
            compact_notice=_turn_compact_notice,
            answered_questions=list(channel.turn_ctx.answered_questions),
          )
          if not _turn_card_ref:
            # esc landed before the first assistant token, so no working
            # card exists yet. Create one so an early interrupt still
            # surfaces a card instead of a silent no-op.
            _adopt_turn_card(
              await channel.send_turn_card(chat_id, card))
            _turn_card_segments.append(_TurnCardSegment(
              message_id=_turn_card_id, start_index=_turn_active_start))
            if phase == "stopping":
              db.set_working(session_id, _turn_card_id, card_id=_turn_card_ref.card_id)
            _register_msg(_turn_card_id, chat_id)
            channel.turn_ctx.turn_card_id = _turn_card_id
            return
          prev_id = _turn_card_id
          # A terminal card: never dropped, whole-card PUT on the entity path.
          _adopt_turn_card(await channel.update_turn_card(
            _turn_card_ref, card, force=True))
          if _turn_card_id != prev_id:
            _register_msg(_turn_card_id, chat_id)
            if _turn_card_segments:
              _turn_card_segments[-1].message_id = _turn_card_id
        except Exception as e:
          log.warning("Failed to update interrupt card: %s", e)
        finally:
          if phase == "stopped":
            db.clear_working(session_id)

      async def _show_stopping() -> None:
        await _clear_ack()
        await _update_interrupt_card("stopping")

      def _await_channel(coro):
        return asyncio.run_coroutine_threadsafe(coro, main_loop_ref).result()

      def _adopt_turn_card(ref: CardRef) -> str:
        """Record the effective card handle; returns its message id."""
        nonlocal _turn_card_id, _turn_card_ref
        _turn_card_ref = ref
        _turn_card_id = ref.message_id
        return _turn_card_id

      # _ensure_card and _update_working are lifted out of _on_event so the
      # askq handler can call them via channel.turn_ctx.redraw to embed an
      # in-flight AskUserQuestion into the working card (no separate card).
      # Both run on the SDK thread (either via _on_event or via the
      # can_use_tool callback) and use _await_channel to marshal IO to the
      # main loop — same threading guarantee as before.

      def _ensure_card():
        """Create the working card if it doesn't exist yet.

        Bake in any current turn_ctx state (pending AskUserQuestion,
        answered history) so the very first card the user sees already
        has the question buttons. Without this the send_card → PATCH
        sequence flashes an empty grey "Working..." card for one frame
        before the question elements land.
        """
        nonlocal _turn_card_id, _turn_card_ref, _turn_active_start, _working_card_in_flight
        if _turn_card_ref:
          return
        _working_card_in_flight = True
        try:
          if _turn_interrupt_phase:
            return
          _await_channel(_clear_ack())
          if not _turn_card_segments:
            _turn_active_start = 0
          card = _build_working_card(
            channel,
            chat_id,
            steps=_turn_steps[_turn_active_start:],
            elapsed=int(time.time() - _turn_start),
            has_tool_calls=_turn_saw_tool,
            answered_questions=list(channel.turn_ctx.answered_questions),
            pending_question=channel.turn_ctx.pending_question,
            meeting=_meeting_controls,
            summary=_turn_live.summary or _turn_prompt_summary,
          )
          _adopt_turn_card(
            _await_channel(channel.send_turn_card(chat_id, card)))
          _turn_card_segments.append(_TurnCardSegment(
            message_id=_turn_card_id, start_index=_turn_active_start))
          db.set_working(
            session_id, _turn_card_id,
            card_id=_turn_card_ref.card_id)
          _register_msg(_turn_card_id, chat_id)
          channel.turn_ctx.turn_card_id = _turn_card_id
        except Exception as e:
          log.error("Working card error: %s", e)
        finally:
          _working_card_in_flight = False

      def _update_working(force: bool = True, *, persist: bool = False, **kwargs):
        """Update the working card with current state.

        ``force=False`` marks a refresh driven by a progress event (a tool or
        thinking step), which is coalesced: the card is re-rendered on EVERY
        event, and a burst of tool calls used to mean many PATCHes per second.
        That burst is what tripped the edge (volc-dcdn 403) into blocking card
        edits for a minute (2026-11-15). A coalesced refresh is never lost —
        the next event renders the same, newer state — while answer/notice/Done
        updates must pass ``force=True`` so nothing final is dropped.
        """
        nonlocal _turn_card_id, _turn_card_ref, _turn_active_start, \
          _last_progress_patch
        if _turn_interrupt_phase:
          return
        if not force:
          interval = CARDKIT_PROGRESS_MIN_INTERVAL
          now = time.monotonic()
          if now - _last_progress_patch < interval:
            return
          _last_progress_patch = now
        if not _turn_card_ref:
          # The card-create call on the first progress event failed
          # (transient Lark connection drop, rate-limit blip, etc).
          # Retry now instead of staying silent for the rest of the
          # turn — if the second attempt also fails, _ensure_card
          # logs and leaves _turn_card_ref None and we exit silently
          # below, same as before.
          _ensure_card()
          if not _turn_card_ref:
            return
        elapsed = int(time.time() - _turn_start)
        # Merge in the AskUserQuestion state so the working card keeps
        # showing both the picks the user already made and any in-flight
        # question buttons. Callers may still pass `current_tool` etc as
        # kwargs.
        ctx_kwargs = {
          "answered_questions": list(channel.turn_ctx.answered_questions),
          "pending_question": channel.turn_ctx.pending_question,
          "meeting": _meeting_controls,
        }
        ctx_kwargs.update(kwargs)
        active_steps = _turn_steps[_turn_active_start:]
        card = _build_working_card(
          channel,
          chat_id,
          steps=active_steps,
          elapsed=elapsed,
          has_tool_calls=_turn_saw_tool,
          status_notice=_turn_status_notice,
          rate_limit_notice=_turn_rate_limit_notice,
          compact_notice=_turn_compact_notice,
          summary=_turn_live.summary or _turn_prompt_summary,
          **ctx_kwargs,
        )
        try:
          if (
            cards.card_exceeds_rollover(card, TURN_CARD_ROLLOVER_BYTE_LIMIT)
            and len(active_steps) > 1
          ):
            new_start = len(_turn_steps) - 1
            freeze_steps = _turn_steps[_turn_active_start:new_start]
            frozen_card = cards.build_turn_card(
              "continued",
              steps=freeze_steps,
              elapsed=elapsed,
              status_notice=_turn_status_notice,
              rate_limit_notice=_turn_rate_limit_notice,
              compact_notice=_turn_compact_notice,
              answered_questions=list(channel.turn_ctx.answered_questions),
              part_label=f"part {len(_turn_card_segments)}",
            )
            prev_id = _turn_card_id
            # The frozen part is FINAL (rolled over, never updated again),
            # so it must never be dropped.
            _adopt_turn_card(_await_channel(
              channel.update_turn_card(_turn_card_ref, frozen_card, force=True)))
            if _turn_card_id != prev_id:
              _register_msg(_turn_card_id, chat_id)
            if _turn_card_segments:
              _turn_card_segments[-1].message_id = _turn_card_id
              _turn_card_segments[-1].end_index = new_start

            _turn_active_start = new_start
            card = _build_working_card(
              channel,
              chat_id,
              steps=_turn_steps[_turn_active_start:],
              elapsed=elapsed,
              has_tool_calls=_turn_saw_tool,
              status_notice=_turn_status_notice,
              rate_limit_notice=_turn_rate_limit_notice,
              compact_notice=_turn_compact_notice,
              summary=_turn_live.summary or _turn_prompt_summary,
              **ctx_kwargs,
            )
            try:
              _adopt_turn_card(_await_channel(
                channel.send_turn_card(chat_id, card)))
            except Exception:
              _turn_card_id = None
              _turn_card_ref = None
              channel.turn_ctx.turn_card_id = ""
              raise
            _turn_card_segments.append(_TurnCardSegment(
              message_id=_turn_card_id, start_index=_turn_active_start))
            db.set_working(
              session_id, _turn_card_id,
              card_id=_turn_card_ref.card_id)
            _register_msg(_turn_card_id, chat_id)
            channel.turn_ctx.turn_card_id = _turn_card_id
            return

          prev_id = _turn_card_id
          # A WORKING card, never a final one: every refresh here may be
          # dropped during a transient edge block. Structural changes to
          # meeting controls also need to land while the model is idle.
          _adopt_turn_card(_await_channel(
            channel.update_turn_card(_turn_card_ref, card, force=persist)))
          if _turn_card_id != prev_id:
            _register_msg(_turn_card_id, chat_id)
            channel.turn_ctx.turn_card_id = _turn_card_id
            if _turn_card_segments:
              _turn_card_segments[-1].message_id = _turn_card_id
        except Exception as e:
          log.debug("Failed to update working card: %s", e)

      # The clock updates the timeline title even while the model is silent.
      async def _elapsed_tick() -> bool:
        ref = _turn_card_ref
        if ref is None:
          return True  # the first progress event has not created the card yet
        # A final card (rollover freeze) is SKIPPED, not a stop: the turn may
        # still be going and the next tick reads the newly adopted ref. Only a
        # ref with no element transport ends the clock here; the turn's end
        # cancels the task.
        return await channel.tick_entity_clock(
          ref,
          cards.turn_duration_title(
            int(time.time() - _turn_start), has_tool_calls=_turn_saw_tool),
          preview=_turn_preview,
          answer_summary=_turn_live.summary,
        )

      # Wire the askq handler's redraw signal to _update_working. The
      # handler mutates channel.turn_ctx.pending_question / answered_questions
      # and calls redraw() after each click; _update_working ensures the
      # working card exists and PATCHes it.
      def _turn_ctx_redraw():
        try:
          _update_working()
        except Exception as e:
          log.warning("turn_ctx redraw failed: %s", e)

      channel.turn_ctx = TurnCardCtx(redraw=_turn_ctx_redraw)

      def _announce_task_started(event: TaskStartedEvent) -> None:
        """Turn-path arming announce: blocks the SDK thread until the card is
        out, so the marker exists before the turn that armed the watch ends.

        The body lives in ``_announce_monitor_started`` because the SAME
        announce has to run for a Monitor armed by a turn the CLI ran on its
        own (see ``_idle_notifier_for``) — where blocking the main loop would
        deadlock the daemon instead (2026-10-30, oc_956058b1…).
        """
        _await_channel(_announce_monitor_started(
          channel, chat_id, _monitor_cards, _announced_tasks,
          lambda tid, desc: db.record_monitor(chat_id, tid, desc),
          lambda mid, text: db.record_sent(mid, text=text, chat_id=chat_id),
          event))

      def _finish_monitor_card(task_id: str, status: str) -> None:
        """Close the watch's card from inside a turn (see _close_monitor_card).

        In-turn TaskDone is only one of the two places a watch ends; one that
        ends between turns surfaces through the idle drainer instead.
        """
        _await_channel(
          _close_monitor_card(channel, _monitor_cards, task_id, status))

      def _on_event(event):
        # Thread safety: this runs on the SDK thread. It mutates _turn_card_id,
        # _turn_steps. The main loop only reads these AFTER
        # asyncio.wait({sdk_task, ...}) completes, which guarantees all
        # _on_event calls have finished. No lock needed.
        nonlocal _turn_card_id, _sdk_session_id, _turn_current_tool
        nonlocal _turn_status_tool
        nonlocal _turn_rate_limit_notice, _turn_compact_notice
        nonlocal _turn_status_notice, _turn_saw_tool
        nonlocal _turn_live
        nonlocal _turn_preview

        if isinstance(event, ProgressEvent):
          _turn_steps.append(cards.ThinkingStep(event.kind, event.summary))
          _turn_current_tool = event.summary if event.kind == "tool" else _turn_current_tool
          # The status banner tracks the CURRENT activity, not the last tool.
          _turn_status_tool = event.summary if event.kind == "tool" else ""
          if event.kind == "tool":
            # Tool-call boundary reached — the turn is in an agentic loop, so
            # boundary-deferred follow-ups can now be folded in as steers. Read
            # by _watch_signals on the main loop (bool write is GIL-atomic).
            _turn_saw_tool = True
          if event.first:
            # Real output is streaming now — drop the pre-first-token
            # placeholder banner (e.g. the recall "reading transcript" hint)
            # so it doesn't linger behind the live progress.
            _turn_status_notice = ""
            _ensure_card()
          if event.kind in ("thinking", "reasoning"):
            # The preview follows the newest activity text. A reasoning block
            # produces no answer deltas, so without this the preview sat on
            # an old narration (or stayed blank) while the Thinking panel
            # kept growing — the card looked frozen although the model was
            # working. Show the grey tail of the newest thinking instead; the
            # next answer delta (or the clock) overwrites it.
            preview = cards.thinking_preview(event.summary)
            if preview:
              _turn_preview = preview
              if _turn_card_ref is not None:
                _await_channel(channel.live_turn_answer(
                  _turn_card_ref, preview,
                  elapsed=int(time.time() - _turn_start)))
          # Progress refreshes coalesce (force=False); the first one paints the
          # card and must not be skipped.
          _update_working(
            force=event.first,
            persist=event.first and _meeting_controls is not None,
            current_tool=_turn_status_tool or None)

        elif isinstance(event, TaskStartedEvent):
          _announce_task_started(event)

        elif isinstance(event, TaskDoneEvent):
          # The watch ended — it must stop being reported as live on the
          # next daemon start.
          try:
            db.clear_monitor(event.task_id)
          except Exception as e:
            log.warning("Failed to clear monitor %s: %s", event.task_id, e)
          # Its card is final; nothing may append to it afterwards — but it
          # must SAY it is final, or a stopped watch reads as a live one.
          _finish_monitor_card(event.task_id, event.status)

        elif isinstance(event, AnswerDeltaEvent):
          # Stage C: the model is producing the answer RIGHT NOW. Show that
          # text as it arrives — no pacing, no padding, and no wait: the
          # channel coalesces to Lark's per-card update cap, and a turn
          # without a card (text-only reply) has nothing to grow. Without
          # deltas (any other adapter) this never fires and the answer lands
          # whole with Done, exactly as it arrived.
          push = _turn_live.on_delta(
            event.delta, reset=event.reset, now=time.monotonic(),
            active=_turn_card_ref is not None)
          _turn_preview = _turn_live.text
          if push:
            _await_channel(channel.live_turn_answer(
              _turn_card_ref, _turn_preview,
              elapsed=int(time.time() - _turn_start)))

        elif isinstance(event, AnswerEvent):
          _turn_steps.append(cards.ThinkingStep("answer", event.text))
          # The completed message is authoritative: reset the live buffer to
          # its full text (the earlier deltas were pieces of it) and show it
          # once. A turn with narration before a tool call replaces the
          # narration with the newest complete message this way.
          _turn_live.on_answer(event.text, now=time.monotonic())
          _turn_preview = _turn_live.text
          if _turn_card_ref is not None:
            _await_channel(channel.live_turn_answer(
              _turn_card_ref, _turn_preview,
              elapsed=int(time.time() - _turn_start)))
          # Don't create card for text-only responses — let them go as
          # plain text messages. Only update if card already exists.
          _update_working()

        elif isinstance(event, RateLimitNoticeEvent):
          new_notice = _format_rate_limit_notice(event)
          if new_notice == _turn_rate_limit_notice:
            return
          _turn_rate_limit_notice = new_notice
          # Surface upstream rate-limit pressure even when the turn hasn't
          # produced any visible work yet — that silence is exactly what we
          # want to explain.
          _ensure_card()
          _update_working()

        elif isinstance(event, StaleLeakNoticeEvent):
          # SDK #788: a stale background-task notification from a prior
          # turn leaked in. The turn is being transparently recovered
          # (reconnect with resume + retry the same prompt). Leave a
          # timeline breadcrumb so the brief delay is explained and the
          # user can correlate it with the daemon log if needed.
          _turn_steps.append(cards.ThinkingStep(
            "reasoning",
            "♻️ Recovered a stale background-task notification "
            f"(SDK #788, task {event.task_id}) — reconnected with resume "
            "and retried this prompt; conversation context preserved."))
          _ensure_card()
          _update_working()

        elif isinstance(event, CompactStartedEvent):
          # PreCompact hook fired — compaction may take 10-60s during which
          # no other SDK messages arrive. Surface a banner above the
          # working state so the silence is explained as it happens.
          # CompactNoticeEvent below replaces this with the post-fact
          # summary (tokens, duration) once compaction finishes.
          _turn_compact_notice = _format_compact_started(event)
          _ensure_card()
          _update_working()

        elif isinstance(event, CompactNoticeEvent):
          # SystemMessage(subtype=compact_boundary) arrived — compaction
          # finished. Swap the "compressing…" banner for a summary
          # banner with tokens + duration so the user can see at a
          # glance what happened during the silent stretch above.
          _turn_compact_notice = _format_compact_notice(event)
          ctx.record_compact(event.pre_tokens, event.post_tokens)
          _ensure_card()
          _update_working()

        elif isinstance(event, SessionAllocatedEvent):
          db.set_sdk_session_id(chat_id, event.session_id, agent, _endpoint_key)
          _sdk_session_id = event.session_id

        elif isinstance(event, DoneEvent):
          _await_channel(_clear_ack())
          if event.session_id:
            db.set_sdk_session_id(
              chat_id, event.session_id, agent, _endpoint_key)
            _sdk_session_id = event.session_id
          if _turn_interrupt_phase:
            if _turn_card_id:
              db.clear_working(session_id)
            return
          elapsed = int(time.time() - _turn_start)
          # Final response = last answer step (if any)
          answer_steps = [s for s in _turn_steps if s.kind == "answer"]
          final_text = answer_steps[-1].content if answer_steps else ""
          # A bare `/compact` turn has no assistant text (the CLI reports
          # success only through compact_boundary). Use the post-fact notice
          # as the Done body and drop the separate info line so it is not
          # shown twice.
          if not final_text and _turn_compact_notice:
            final_text = _turn_compact_notice
            _turn_compact_notice = ""
          # A steer made this turn answer two questions. Keep the interrupted
          # answer in the body instead of letting the Done card show only the
          # last one (the other would be buried in the Thinking panel).
          body_segments = _done_body_segments(_steer_answers, final_text, prior_answers=event.prior_answers)
          original_parts = body_segments or [final_text]
          delivery = _await_channel(channel.deliver_reply_artifacts(
            chat_id, original_parts,
            thread_anchor=_turn_card_ref.anchor if _turn_card_ref else "",
            source_message_id=reply.message_id if not reply.is_internal else "",
            working_dir=project_dir,
            turn_card=_turn_card_ref,
          ))
          ctx.total_cost += event.cost
          ctx.record_context_usage(event.usage)
          if delivery.finalized_card is not None:
            prev_id = _turn_card_id
            _adopt_turn_card(delivery.finalized_card)
            if prev_id != _turn_card_id and _turn_card_segments:
              _turn_card_segments[-1].message_id = _turn_card_id
            _register_msg(_turn_card_id, chat_id)
            db.clear_working(session_id)
            db.record_sent(_turn_card_id, text=final_text, chat_id=chat_id)
            return
          rendered_parts = delivery.parts
          rendered_answers = dict(zip(original_parts, rendered_parts, strict=True))
          recorded_text = final_text
          final_text = rendered_parts[-1]
          if body_segments is not None:
            body_segments = [part for part in rendered_parts if part.strip()]
            final_text = body_segments[-1] if body_segments else ""
          # Ask the active coding agent for any agent-specific note to tack
          # onto the response (e.g. Claude warns when the session jsonl is
          # getting large so the user remembers to /clear).
          if final_text:
            trailing = coding_agent.trailing_note(_sdk_session_id)
            if trailing:
              final_text = final_text + trailing
              recorded_text = recorded_text + trailing
          # Preserve the same timeline the user saw while the card was
          # working. The final answer is still rendered inline as the done
          # body, but keeping answer steps here preserves the working-phase
          # grouping inside the collapsible Thinking panel.
          thinking = [
            dataclasses.replace(step, content=rendered_answers[step.content])
            if step.kind == "answer" and step.content in rendered_answers else step
            for step in _turn_steps[_turn_active_start:]
          ]
          # Stage C (CARDKIT_PLAN.md): put the COMPLETE answer on the entity
          # card right before the Done PUT. With a real token stream the user
          # has already watched it grow (live_turn_answer); without one this
          # is where the answer first appears — in one step, because that is
          # how it arrived. No artificial pacing either way: the channel
          # returns immediately. A legacy card (and any channel without the
          # entity transport) is a no-op, so the agent stays channel-agnostic.
          if _turn_card_ref is not None and final_text:
            _adopt_turn_card(_await_channel(
              channel.stream_turn_answer(
                _turn_card_ref, final_text, elapsed=elapsed)))
          elif _turn_card_ref is not None:
            # No answer text: nothing to write, but a live reveal may still
            # be armed (an interrupted turn). Release it so the Done
            # replacement is not raced by a late partial PATCH.
            _await_channel(channel.stop_turn_answer_stream(_turn_card_ref))
          if _turn_card_ref is not None:
            prev_id = _turn_card_id
            _adopt_turn_card(_update_done_card_with_fallback(
              channel=channel,
              chat_id=chat_id,
              turn_card=_turn_card_ref,
              final_text=final_text,
              body_segments=body_segments,
              thinking=thinking,
              elapsed=elapsed,
              has_tool_calls=_turn_saw_tool,
              usage=event.usage,
              compact_notice=_turn_compact_notice,
              await_channel=_await_channel,
              register_msg=_register_msg,
              answered_questions=list(channel.turn_ctx.answered_questions),
              send_text_fallback=lambda text: _await_channel(
                _send_response(channel, chat_id, text, db)),
            ))
            if _turn_card_id != prev_id and _turn_card_segments:
              _turn_card_segments[-1].message_id = _turn_card_id
            db.clear_working(session_id)
            if recorded_text:
              db.record_sent(_turn_card_id, text=recorded_text, chat_id=chat_id)
          else:
            # Pure text response with no tools and no card created
            if final_text:
              _await_channel(_send_response(channel, chat_id, final_text, db))

      # A recall turn's first SDK token can take a long time (resume +
      # reading the past transcript); until then only non-progress
      # SystemMessages arrive, so the working card would otherwise not
      # appear until first-token — ~80s in practice — leaving the user on
      # the recall ack. Send the working card up front with a blue status
      # banner so the silence is explained as it happens. The first real
      # ProgressEvent clears the banner (see _on_event) and reuses this
      # card (_ensure_card no-ops once _turn_card_ref is set). Done on the
      # main loop with a direct await — unlike _ensure_card (built for the
      # SDK thread, which would deadlock on run_coroutine_threadsafe here).
      if user_message.startswith(_RECALL_PROMPT_PREFIX) and not _turn_card_ref:
        _turn_status_notice = (
          "📖 Reading the recalled session transcript… the first turn can "
          "take a while before output starts.")
        try:
          await _clear_ack()
          card = _build_working_card(
            channel,
            chat_id,
            elapsed=int(time.time() - _turn_start),
            status_notice=_turn_status_notice,
            summary="Reading the recalled session…",
            answered_questions=list(channel.turn_ctx.answered_questions),
            pending_question=channel.turn_ctx.pending_question,
          )
          _adopt_turn_card(await channel.send_turn_card(chat_id, card))
          _turn_card_segments.append(_TurnCardSegment(
            message_id=_turn_card_id, start_index=_turn_active_start))
          db.set_working(
            session_id, _turn_card_id,
            card_id=_turn_card_ref.card_id)
          _register_msg(_turn_card_id, chat_id)
          channel.turn_ctx.turn_card_id = _turn_card_id
        except Exception as e:
          log.warning("Failed to send recall placeholder card: %s", e)

      if _native_prompt is not None:
        # Leave pending shell contexts / pacing hint / restart notice for the
        # next ordinary turn — this prompt must stay the bare command line.
        log.info("Delivering native slash command verbatim: %s",
                 _native_prompt)
        prompt_for_agent = _native_prompt
      else:
        if _pending_shell_contexts:
          log.info(
            "Injecting %d shell context(s) into next turn",
            len(_pending_shell_contexts),
          )
          shell_context = "\n\n".join(_pending_shell_contexts)
          _pending_shell_contexts.clear()
          user_message = shell_context + "\n\n[User message]\n" + user_message

        if _pending_pacing_hint:
          log.info("Prepending pacing hint after prior timeout")
          prompt_for_agent = _PACING_HINT_PREFIX + user_message
          _pending_pacing_hint = False
        else:
          prompt_for_agent = user_message
        if _pending_restart_notice:
          log.info("Injecting the restart monitor notice into this turn")
          prompt_for_agent = _pending_restart_notice + "\n\n" + prompt_for_agent
          _pending_restart_notice = ""
      done_event: DoneEvent | None = None

      def _capture_done(event: TurnEvent) -> None:
        nonlocal done_event
        if isinstance(event, DoneEvent):
          done_event = event
        else:
          _on_event(event)

      signal_detected = None
      voice_url = meeting.voice_url if meeting else ""
      prepared_require_wake = need_mention
      meeting_tool = None
      if voice_url:
        camera_options = {"doubao": True} if agent == "doubao" else {}
        meeting_tool = channel.meeting_voice(voice_url, require_wake=prepared_require_wake, **camera_options)
      # Each muted interval reserves a slot before dictation returns any text.
      voice_transcript: _MeetingTranscriptHistory = []
      dictation_notice = _DictationNotice(channel, chat_id, db)
      voice_started_at = 0.0
      voice_connected = False
      voice_failed = False
      voice_running = False
      active_voice_tool: MeetingVoiceTool | None = None
      recording_tool: MeetingVoiceTool | None = None
      voice_recording = False
      controls_refresh: asyncio.Task[None] | None = None
      voice_policy_settled: asyncio.Event | None = None
      voice_publish: asyncio.Task[None] | None = None
      voice_card_ready: asyncio.Task[None] | None = None
      voice_publication_started = asyncio.Event()
      voice_drafts: dict[tuple[str, str], VoiceTranscriptEvent] = {}
      voice_delivery = MeetingTranscriptDelivery()
      voice_refresh: asyncio.Task[None] | None = None
      voice_dirty = False

      async def _deliver_voice_text_reply(event: VoiceTextReplyEvent) -> None:
        try:
          async for msg_id, text in channel.send_voice_text_reply(
            chat_id, event.source_message_id, event.text,
          ):
            _register_msg(msg_id, chat_id)
            db.record_sent(msg_id, text=text, chat_id=chat_id)
        except Exception as exc:
          log.warning("Voice text reply delivery failed: %s", exc)

      async def _render_voice_transcript(
        source: IncomingMessage, url: str, started_at: float, delivery: MeetingTranscriptDelivery,
        segments: list[VoiceTranscriptEvent], drafts: list[VoiceTranscriptEvent], *,
        final: bool, incomplete: bool = False,
      ) -> None:
        try:
          await channel.update_meeting_transcript(
            source, url, started_at, segments, drafts,
            delivery=delivery, final=final, incomplete=incomplete,
          )
        finally:
          for message_id in delivery.new_messages:
            _register_msg(message_id, source.chat_id)
          delivery.new_messages.clear()

      async def _refresh_voice_card() -> None:
        nonlocal voice_dirty
        while voice_dirty and voice_publish is None:
          voice_dirty = False
          try:
            segments, pending = _live_meeting_transcript(voice_transcript)
            await _render_voice_transcript(
              reply, voice_url, voice_started_at, voice_delivery, segments,
              [*pending, *voice_drafts.values()], final=False,
            )
          except Exception as exc:
            log.warning("Live meeting transcript update failed, retrying the latest snapshot: %s", exc)
            voice_dirty = True
            await asyncio.sleep(1)
          else:
            await asyncio.sleep(0.4)

      def _queue_voice_card(event: VoiceTranscriptEvent | None = None) -> None:
        nonlocal voice_dirty, voice_refresh
        if voice_publish is not None:
          return
        if event is not None:
          key = (event.role, event.item_id)
          if event.final:
            previous = voice_drafts.pop(key, None)
            # The older flat stream has no utterance IDs. If a completion
            # matches a prefix, keep any remaining text waiting for its own done.
            if not event.item_id and previous is not None and event.text:
              draft = previous.text.lstrip()
              if draft.startswith(event.text) and (remaining := draft[len(event.text):].strip()):
                voice_drafts[key] = dataclasses.replace(previous, text=remaining)
            if event.text.strip():
              voice_transcript.append(event)
          else:
            previous = voice_drafts.get(key)
            voice_drafts[key] = (dataclasses.replace(event, text=previous.text + event.text)
                                 if previous else event)
          if not (event.text or (previous and previous.text)):
            return
        voice_dirty = True
        if voice_refresh is None or voice_refresh.done():
          voice_refresh = asyncio.create_task(_refresh_voice_card())

      def _capture_voice(event: TurnEvent) -> None:
        nonlocal voice_connected
        if isinstance(event, VoiceTranscriptEvent):
          if event.role == "user" or not voice_recording:
            main_loop_ref.call_soon_threadsafe(_queue_voice_card, event)
        elif isinstance(event, VoiceMediaStartedEvent):
          voice_connected = True
          main_loop_ref.call_soon_threadsafe(_open_voice_controls)
        elif isinstance(event, VoiceTextReplyEvent):
          _await_channel(_deliver_voice_text_reply(event))
        elif isinstance(event, VoiceMediaEndedEvent):
          main_loop_ref.call_soon_threadsafe(_start_voice_publication, event.incomplete)
        else:
          _capture_done(event)

      def _open_voice_controls() -> None:
        nonlocal _meeting_controls, controls_refresh
        if signal_detected or not voice_running or _meeting_controls is not None or voice_publish is not None:
          return
        _meeting_controls = cards.MeetingControls(uuid.uuid4().hex)
        # Audio-only providers may never send another progress event.
        controls_refresh = asyncio.create_task(
          _refresh_meeting_controls(lambda: _update_working(persist=True)))

      def _reserve_recording() -> tuple[Callable[[str], None], Callable[[], None]]:
        recording = _MeetingRecording()
        voice_transcript.append(recording)
        publication_started = voice_publication_started
        refresh = _queue_voice_card

        def on_text(text: str) -> None:
          recording.segments.append(VoiceTranscriptEvent("user", text))
          if not publication_started.is_set():
            refresh()

        def on_complete() -> None:
          recording.complete = True
          if not publication_started.is_set():
            refresh()

        return on_text, on_complete

      def _start_voice_publication(incomplete: bool) -> asyncio.Task[None]:
        nonlocal voice_publish, voice_card_ready, _meeting_controls
        if voice_publish is None:
          _meeting_controls = None
          voice_publication_started.set()
          voice_card_ready = asyncio.create_task(_finish_live_voice_card())
          voice_publish = asyncio.create_task(_deliver_voice_transcript(
            reply, voice_url, voice_started_at, voice_transcript, list(voice_drafts.values()),
            voice_delivery, voice_card_ready, recording_tool, incomplete, dictation_notice,
          ))
          _meeting_transcript_tasks.add(voice_publish)
          voice_publish.add_done_callback(_meeting_transcript_tasks.discard)
        return voice_publish

      async def _publish_voice_transcript() -> None:
        if voice_publish is None and not voice_started_at:
          return
        publication = _start_voice_publication(voice_failed)
        if voice_card_ready is not None:
          await _settle_meeting_publication(
            voice_card_ready, publication, recording=recording_tool is not None)

      async def _finish_live_voice_card() -> None:
        if _turn_card_ref is not None and voice_running and not signal_detected:
          await asyncio.to_thread(_update_working, persist=True)
        if voice_refresh is not None:
          await voice_refresh

      async def _deliver_voice_transcript(
        source: IncomingMessage, url: str, started_at: float,
        history: _MeetingTranscriptHistory, drafts: list[VoiceTranscriptEvent],
        delivery: MeetingTranscriptDelivery, ready: asyncio.Task[None],
        recorder: MeetingVoiceTool | None, incomplete: bool, notice: _DictationNotice,
      ) -> None:
        await ready
        recording_incomplete = False
        if recorder is not None:
          try:
            recording_incomplete = await recorder.finish_recording()
          except asyncio.CancelledError:
            # Shutdown gives the worker a bounded grace period. Publish what
            # it has completed before the channel is closed.
            recording_incomplete = True
          except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Could not finish Lark meeting transcription: %s", exc)
            recording_incomplete = True
        segments = _meeting_transcript_segments(history)
        if recording_incomplete:
          await notice.finish()
        if delivery.active_card is None and not segments:
          return
        try:
          await _render_voice_transcript(
            source, url, started_at, delivery, segments, drafts,
            final=True, incomplete=incomplete,
          )
        except Exception as exc:
          log.warning("Meeting transcript delivery failed: %s", exc)
          try:
            await _send_response(channel, chat_id, "语音对话记录发送失败。", db)
          except Exception as notice_exc:
            log.warning("Meeting transcript delivery notice failed: %s", notice_exc)

      async def _run_turn() -> tuple[float, JsonObject]:
        nonlocal voice_started_at, voice_failed, voice_running, active_voice_tool
        if meeting_tool is None:
          return await coding_agent.run_turn(prompt_for_agent, _capture_done)
        async with meeting_tool as tool:
          require_wake = prepared_require_wake
          result = await coding_agent.run_turn(
            f"{prompt_for_agent}\n\n{tool.instruction}", _capture_done,
          )
          if tool.bridge is None or signal_detected:
            return result
          voice_started_at = time.time()
          try:
            while require_wake != need_mention and not signal_detected:
              require_wake = need_mention
              await tool.reconfigure_wake(require_wake=require_wake)
            bridge = tool.bridge
            if bridge is None or signal_detected:
              return result
            active_voice_tool = tool
            voice_running = True
            try:
              return await coding_agent.run_voice(bridge, _capture_voice)
            finally:
              voice_running = False
              active_voice_tool = None
              if controls_refresh is not None:
                await controls_refresh
              if voice_policy_settled is not None:
                await voice_policy_settled.wait()
          except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            if signal_detected:
              return result
            voice_failed = True
            if voice_connected:
              log.warning("Meeting voice disconnected: %s", exc)
              notice = "已加入飞书会议，语音连接随后中断。"
            else:
              log.warning("Could not attach voice after joining the Lark meeting: %s", exc)
              provider = "豆包" if agent == "doubao" else "Codex"
              notice = f"已加入飞书会议，{provider} 语音接通失败。"
            detail = str(exc).strip()
            await asyncio.to_thread(_capture_done, AnswerEvent(f"{notice}\n\n{detail}" if detail else notice))
            return result

      sdk_task = asyncio.create_task(_run_turn())
      elapsed_task = asyncio.create_task(_run_elapsed_clock(
        _elapsed_clock, _elapsed_tick, CARDKIT_CLOCK_INTERVAL))

      # Concurrent signal watcher: read events during SDK execution
      _pending_msgs: list[IncomingMessage] = []
      _pending_separate_ids: set[str] = set()
      _arrival_order: dict[str, int] = {}
      _inflight_followup: asyncio.Task[None] | None = None
      # Follow-ups folded into THIS turn via steering, tracked so we can
      # detect (at turn end) any the turn never actually consumed and
      # re-queue them using the adapter's delivery receipt.
      _steered_this_turn: list[tuple[IncomingMessage, str, SteerReceipt, str, str]] = []
      # Answers a steer interrupted. The CLI runs the steered message as a
      # SECOND query, so the turn ends up with two complete answers — but the
      # Done card's body is only the LAST answer step, which demoted the
      # first one into the collapsible timeline. Capture it at steer time so
      # the card can show both (2026-10-29).
      _steer_answers: list[str] = []
      # Follow-ups that arrived BEFORE this turn reached its first tool-call
      # boundary. We hold them here instead of steering immediately: folding a
      # brand-new question into a still-running text-only answer makes the reply
      # land on the previous question's card (the "答上一个问题" bug). Once the
      # turn hits a tool boundary (_turn_saw_tool) they are steered in as genuine
      # course-corrections; if the turn ends text-only they fall through to
      # _pending_msgs and run as their own next turn. This mirrors the
      # boundary-deferred steering used by Cursor / Claude Code.
      _deferred_steers: list[tuple[IncomingMessage, str]] = []
      _pending_ack_msg_id: str = ""
      _pending_ack_reaction_id: str = ""

      async def _dispatch_inline(response: str | None, msg: IncomingMessage) -> None:
        """Handle an inline-safe command during an active turn."""
        nonlocal need_mention, autoesc, voice_policy_settled
        try:
          # Remove THINKING reaction from the command message
          if msg.message_id:
            await channel.add_reaction(msg.message_id, "DONE")

          if response == "__autoapprove_toggle__":
            cur = db.get_session(db._session_id) or {}
            enabled = not bool(cur.get("autoapprove"))
            db.set_autoapprove(chat_id, enabled)
            await _send_response(
              channel, chat_id,
              f"Auto-approve **{'enabled' if enabled else 'disabled'}**.", db)
          elif response and response.startswith("__autoapprove__:"):
            enabled = response.endswith(":on")
            db.set_autoapprove(chat_id, enabled)
            await _send_response(
              channel, chat_id,
              f"Auto-approve **{'enabled' if enabled else 'disabled'}**.", db)
          elif response == "__autoesc_toggle__":
            autoesc = not autoesc
            db.set_autoesc(chat_id, autoesc)
            await _send_response(
              channel, chat_id,
              f"Auto-esc **{'on' if autoesc else 'off'}** "
              f"— new messages {'will' if autoesc else 'will not'} "
              f"cancel the running turn.", db)
          elif response and response.startswith("__autoesc__:"):
            autoesc = response.endswith(":on")
            db.set_autoesc(chat_id, autoesc)
            await _send_response(
              channel, chat_id,
              f"Auto-esc **{'on' if autoesc else 'off'}** "
              f"— new messages {'will' if autoesc else 'will not'} "
              f"cancel the running turn.", db)
          elif response and (response == "__mention_toggle__" or response.startswith("__mention__:")):
            enabled = not need_mention if response == "__mention_toggle__" else response.endswith(":on")
            tool = active_voice_tool if enabled != need_mention else None
            if tool is not None:
              voice_policy_settled = asyncio.Event()
            try:
              group_config = gcfg.load_config(channel.token, chat_id)
              if tool is not None:
                try:
                  await tool.reconfigure_wake(require_wake=enabled)
                except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                  log.warning("Could not switch the Lark meeting's wake requirement: %s", exc)
                  await _send_response(channel, chat_id, (
                    "Could not switch the meeting's wake requirement. "
                    f"{exc or 'The audio gate did not confirm the change.'}"
                  ), db)
                  return
              group_config["need_mention"] = enabled
              try:
                gcfg.save_config(channel.token, chat_id, group_config)
              except Exception as exc:
                log.warning("Could not save the Lark mention requirement: %s", exc)
                if tool is not None:
                  try:
                    await tool.reconfigure_wake(require_wake=need_mention)
                  except (OSError, RuntimeError, TimeoutError, ValueError) as rollback_exc:
                    log.warning("Could not restore the meeting's previous wake requirement: %s", rollback_exc)
                    if tool.bridge is not None:
                      await tool.bridge.close()
                await _send_response(channel, chat_id, "Could not save the @mention requirement.", db)
                return
              need_mention = enabled
              notice = ""
              if tool is not None:
                notice = (" The current meeting now requires a wake phrase." if enabled
                          else " The current meeting now passes audio through directly.")
              await _send_response(
                channel, chat_id,
                f"@mention requirement **{'on' if need_mention else 'off'}**.{notice}", db)
            finally:
              if voice_policy_settled is not None:
                voice_policy_settled.set()
                voice_policy_settled = None
          elif response == "__norm_list__":
            from .norms import get_norms
            norms = get_norms(channel.token, chat_id)
            if norms:
              lines = ["**Group Norms**\n"]
              for name, text in norms.items():
                lines.append(f"- **{name}**: {text}")
              await _send_response(channel, chat_id, "\n".join(lines), db)
            else:
              await _send_response(channel, chat_id, "No norms configured.", db)
          elif response and response.startswith("__norm_add__:"):
            from .norms import add_norm
            _, rest = response.split(":", 1)
            name, text = rest.split(":", 1)
            add_norm(channel.token, chat_id, name, text)
            await _send_response(channel, chat_id, f"Norm **{name}** added.", db)
          elif response and response.startswith("__norm_remove__:"):
            from .norms import remove_norm
            name = response.split(":", 1)[1]
            if remove_norm(channel.token, chat_id, name):
              await _send_response(channel, chat_id, f"Norm **{name}** removed.", db)
            else:
              await _send_response(channel, chat_id, f"Norm **{name}** not found.", db)
          elif response and response.startswith("__name__:"):
            new_name = response.split(":", 1)[1]
            try:
              from .lark import api as lark_api
              lark_api.update_chat_info(channel.token, chat_id, {"name": new_name})
              await _send_response(channel, chat_id, f"Renamed to **{new_name}**.", db)
            except Exception as e:
              await _send_response(channel, chat_id, f"Rename failed: {e}", db)
          elif response == "__diag__":
            await _handle_diag(channel, chat_id, project_dir, db)
          elif response and response.startswith("__model_picker__"):
            # Sending the picker card during an active turn is fine —
            # it only displays the (optionally filtered) dropdown; the
            # submit click is what actually switches the model and that
            # path is queued behind any in-flight turn by the top-level
            # card.action handler (it push_back's an internal /model).
            await _send_model_picker(
              channel, chat_id, project_dir, ctx, db,
              filter_text=response.partition(":")[2].strip(),
            )
          elif response == "__agent_picker__":
            # Same reasoning as __model_picker__: only displays the dropdown;
            # submit's actual switch is queued behind the in-flight turn.
            await _send_agent_picker(channel, chat_id, ctx, db)
          elif response in ("__version__", "__upgrade_check__"):
            task = asyncio.create_task(_send_runtime_diagnostic(response))
            diagnostic_tasks.add(task)
            task.add_done_callback(diagnostic_tasks.discard)
          elif response == "__session_picker__":
            # Same reasoning: only displays the session list; the recall fires
            # when a Recall button is clicked (queued behind the in-flight turn
            # by the in-turn card.action handler below).
            await _send_session_picker(
              channel, chat_id, project_dir, db, _sdk_session_id)
          elif response and response.startswith("__btw__:"):
            # During a running turn, run the side question in the
            # background so the signal watcher keeps reacting to
            # esc/stop and the main turn is never blocked or touched.
            btw_q = response.split(":", 1)[1]
            btw_task = asyncio.create_task(
              _handle_btw(
                channel, chat_id, coding_agent, _sdk_session_id, btw_q))
            _btw_tasks.add(btw_task)
            btw_task.add_done_callback(_btw_tasks.discard)
          elif response and response.startswith(commands.FORK_DISPATCH_PREFIXES):
            # Open a branch mid-turn: spawned so the signal watcher keeps
            # reacting to esc/stop and the main turn is never touched. It runs
            # concurrently on its own SDK subprocess. `__fork__` = writable
            # (git worktree), `__consult__` = the read-only branch, the
            # `_fresh` kinds start with NO parent transcript, and `_safe`
            # kinds are the opt-in sandboxed workspace (`--isolated`); the
            # default branch inherits the parent session's settings.
            kind, fork_prompt = response.split(":", 1)
            writable, fresh, isolated = commands.parse_fork_kind(kind)
            _spawn_fork(fork_mgr.open(
              main_agent=coding_agent, anchor_msg_id=msg.message_id,
              parent_sid=_sdk_session_id, project_dir=project_dir,
              model=model, prompt=fork_prompt,
              writable=writable, fresh=fresh, isolated=isolated))
          elif response == "__fork_close__":
            await _send_response(
              channel, chat_id,
              commands.close_outside_branch_text(msg.thread_id),
              db)
          elif response == "__diff__":
            await _dispatch_diff(
              channel, chat_id, project_dir, msg.message_id, background=_diff_tasks)
          elif response == "__forks__":
            await _send_forks_listing(channel, chat_id, fork_mgr, db)
          elif response and response.startswith("__effort_picker__:"):
            await _send_effort_picker(response.partition(":")[2])
          elif response:
            # Text responses: /ping, /cost, /help, /usage, /guest help, /norm help
            await _send_response(channel, chat_id, response, db)
        except Exception as e:
          log.warning("Inline command error: %s", e)

      async def _ack_pending(msg: IncomingMessage) -> None:
        """Move the OneSecond reaction to the latest pending message."""
        nonlocal _pending_ack_msg_id, _pending_ack_reaction_id
        # Remove from previous message
        if _pending_ack_msg_id and _pending_ack_reaction_id:
          try:
            await channel.remove_reaction(
              _pending_ack_msg_id, _pending_ack_reaction_id)
          except Exception:
            pass
          _pending_ack_msg_id = ""
          _pending_ack_reaction_id = ""
        # Add to new message
        if msg.message_id:
          try:
            _pending_ack_reaction_id = await channel.add_reaction(
              msg.message_id, "OneSecond")
            _pending_ack_msg_id = msg.message_id
          except Exception as exc:
            log.warning("Failed to ack pending message: %s", exc)

      async def _clear_pending_ack() -> None:
        """Remove the OneSecond reaction (before THINKING replaces it)."""
        nonlocal _pending_ack_msg_id, _pending_ack_reaction_id
        if _pending_ack_msg_id and _pending_ack_reaction_id:
          try:
            await channel.remove_reaction(
              _pending_ack_msg_id, _pending_ack_reaction_id)
          except Exception:
            pass
          _pending_ack_msg_id = ""
          _pending_ack_reaction_id = ""

      async def _mark_absorbed(message_id: str) -> str:
        """The follow-up was folded (steered) into the running turn. It just
        got the OneSecond pending ack like any other mid-turn message; swap
        that for Get so the user sees it was absorbed, not merely queued.
        Clears the pending-ack tracking so the next queued message starts the
        OneSecond chain fresh.
        """
        nonlocal _pending_ack_msg_id, _pending_ack_reaction_id
        if _pending_ack_msg_id == message_id and _pending_ack_reaction_id:
          try:
            await channel.remove_reaction(
              _pending_ack_msg_id, _pending_ack_reaction_id)
          except Exception as exc:
            log.warning("Failed to clear OneSecond on absorbed %s: %s",
                        message_id, exc)
          _pending_ack_msg_id = ""
          _pending_ack_reaction_id = ""
        try:
          return await channel.add_reaction(message_id, "Get")
        except Exception as exc:
          log.warning("Failed to ack absorbed message: %s", exc)
          return ""

      async def _submit_followup(msg: IncomingMessage, text: str) -> None:
        if sdk_task.done() or channel.permission_active:
          _pending_msgs.append(msg)
          return
        answer = (
          _turn_steps[-1].content if _turn_steps and _turn_steps[-1].kind == "answer" else ""
        )
        receipt = await coding_agent.submit_steer(text, msg.message_id)
        if receipt is None:
          _pending_msgs.append(msg)
          return
        if receipt.accepted:
          log.info("Steered message into running turn: %s", msg.message_id)
        get_id = await _mark_absorbed(msg.message_id) if receipt.accepted and msg.message_id else ""
        _steered_this_turn.append((msg, text, receipt, get_id, answer))

      async def _handle_followup(msg: IncomingMessage, text: str) -> None:
        if msg.message_id:
          await _ack_pending(msg)
        if not text:
          _pending_msgs.append(msg)
        elif not _turn_saw_tool and not voice_running:
          _deferred_steers.append((msg, text))
        else:
          await _submit_followup(msg, text)

      async def _run_followup(coro: Awaitable[None]) -> None:
        nonlocal _inflight_followup
        task = asyncio.create_task(coro)
        _inflight_followup = task
        await asyncio.shield(task)
        _inflight_followup = None

      async def _settle_steers(stopped: bool) -> None:
        if _inflight_followup is not None:
          await _inflight_followup
        if _steered_this_turn:
          try:
            await asyncio.to_thread(
              coding_agent.settle_steers,
              [(text, receipt) for _, text, receipt, _, _ in _steered_this_turn],
            )
          except Exception as exc:
            log.warning("Steer transcript check failed: %s", exc)
        for msg, _, receipt, get_id, answer in _steered_this_turn:
          if receipt.disposition in ("consumed", "pending"):
            if answer and not receipt.client_id:
              _steer_answers.append(answer)
            if msg.message_id and not get_id and receipt.disposition == "consumed":
              await _mark_absorbed(msg.message_id)
            continue
          if msg.message_id and get_id:
            try:
              await channel.remove_reaction(msg.message_id, get_id)
            except Exception as exc:
              log.warning("Failed to revert Get for steer %s: %s", msg.message_id, exc)
          notice = receipt.notice
          if receipt.disposition == "unknown":
            notice = unknown_steer_message(receipt.client_id)
          if notice:
            anchor = msg.parent_id or (msg.message_id if msg.thread_id else "")
            try:
              if anchor:
                await channel.send_text_in_thread(anchor, notice)
              else:
                await channel.send_text(chat_id, notice)
            except Exception as exc:
              log.warning("Could not report uncertain steer %s: %s", receipt.client_id, exc)
          if receipt.disposition == "unconsumed" and not stopped:
            _pending_msgs.append(msg)

      def _drain_deferred_to_pending() -> None:
        _pending_msgs.extend(msg for msg, _ in _deferred_steers)
        _deferred_steers.clear()
        _pending_msgs.sort(key=lambda msg: _arrival_order.get(msg.message_id, len(_arrival_order)))

      async def _watch_signals():
        nonlocal signal_detected, _meeting_controls, recording_tool, voice_recording
        while not sdk_task.done():
          # Fold any boundary-deferred follow-ups now that the turn has reached
          # a tool-call boundary — the SDK is in an agentic loop, so a steer is
          # a genuine course-correction, not a new question glued onto a
          # finishing text answer.
          while _turn_saw_tool and _deferred_steers and not sdk_task.done():
            msg, text = _deferred_steers.pop(0)
            await _run_followup(_submit_followup(msg, text))
          if sdk_task.done():
            break
          # If permission handler is reading the queue, yield to it
          if channel.permission_active:
            await asyncio.sleep(0.2)
            continue
          msg = await channel.receive(timeout=0.2 if _deferred_steers else 5)
          if msg is None:
            continue
          _arrival_order.setdefault(msg.message_id, len(_arrival_order))
          # Double-check: if permission became active while we waited,
          # push back the message so permission handler can read it
          if channel.permission_active:
            channel.push_back(msg)
            await asyncio.sleep(0.1)
            continue
          # Scope to this session's chat
          if msg.chat_id and msg.chat_id != chat_id:
            continue
          # Handle message recall: remove from pending queue
          if msg.event_type == "im.message.recalled_v1":
            recalled_id = msg.message_id
            before = len(_pending_msgs) + len(_deferred_steers)
            _deferred_steers[:] = [
              (m, text) for m, text in _deferred_steers if m.message_id != recalled_id
            ]
            _pending_msgs[:] = [
              m for m in _pending_msgs if m.message_id != recalled_id
            ]
            if len(_pending_msgs) + len(_deferred_steers) < before:
              log.info("Recalled message %s removed from pending queue", recalled_id)
              # Update OneSecond ack to the new last pending message
              if _pending_msgs:
                await _ack_pending(_pending_msgs[-1])
              else:
                await _clear_pending_ack()
            continue
          # Handle Stop button card action (check authorization)
          if msg.event_type == "card.action.trigger":
            action = str(msg.action_value.get("action", ""))
            if action.startswith(cards.MEETING_VOICE_ACTION):
              control_id, _, selection = action.removeprefix(cards.MEETING_VOICE_ACTION).partition(":")
              tool = active_voice_tool
              if (tool is None or _meeting_controls is None or control_id != _meeting_controls.token
                  or not monitor.is_privileged(msg.operator_id, operator_open_id, _member_roles)):
                continue
              if selection == "leave":
                await channel.stop_turn_answer_stream(_turn_card_ref)
                signal_detected = "stop"
                return
              command, _, revision = selection.partition(":")
              if (command not in ("mute", "unmute") or revision != str(_meeting_controls.revision)
                  or (command == "mute") == voice_recording):
                continue
              recording_tool = tool
              try:
                mute = command == "mute"
                if mute:
                  on_text, on_complete = _reserve_recording()
                  notice = await tool.set_recording_only(
                    True, on_text, on_complete=on_complete, on_failure=dictation_notice.notify)
                else:
                  notice = await tool.set_recording_only(False)
              except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                log.warning("Could not change Lark meeting recording mode: %s", exc)
                await _send_response(channel, chat_id, f"无法切换会议静音。{exc}", db)
              else:
                voice_recording = command == "mute"
                if voice_recording:
                  for key in list(voice_drafts):
                    if key[0] == "assistant":
                      del voice_drafts[key]
                  _queue_voice_card()
                if _meeting_controls is not None:
                  _meeting_controls = dataclasses.replace(
                    _meeting_controls, recording_only=voice_recording, revision=_meeting_controls.revision + 1,
                  )
                  await _run_followup(asyncio.to_thread(_update_working, persist=True))
                if notice:
                  await _send_response(channel, chat_id, notice, db)
              continue
            if action.startswith(ACTION_PREFIX):
              # Preserve the action as a separate event. Its confirmation may
              # queue an upgrade or a new turn, neither of which may steer.
              _pending_msgs.append(msg)
              continue
            # §3.3 invariant 4: an open answer stream must be closed before
            # the interaction is handled, or the platform keeps animating the
            # old update while the user's Stop/picker click is processed.
            # Never raises (best-effort, see Channel.stop_turn_answer_stream).
            await channel.stop_turn_answer_stream(_turn_card_ref)
            if action == "shell_abort":
              job_id = str(msg.action_value.get("job_id", ""))
              if monitor.is_privileged(
                  msg.operator_id, operator_open_id, _member_roles):
                await shell_manager.abort(job_id)
              else:
                log.info("Ignoring unauthorized shell abort by %s", msg.operator_id)
              continue
            # Relay-originated stop signals are already authenticated by the relay.
            # Raw "__stop__" actions should still require operator authorization.
            if action == "stop":
              signal_detected = "stop"
              return
            if action == "__stop__" and monitor.is_privileged(
                msg.operator_id, operator_open_id, _member_roles):
              signal_detected = "stop"
              return
            if action.startswith("fork_stop:"):
              # Fork-scoped Stop during a main turn — interrupt that fork's
              # turn only; the main turn (this watcher) keeps running, so we do
              # NOT set signal_detected. Spawned so it never blocks the watcher.
              from .guests import is_authorized_sender
              if operator_open_id and not is_authorized_sender(
                  msg.operator_id, operator_open_id, _member_roles):
                log.info("Ignoring unauthorized in-turn fork stop by %s",
                         msg.operator_id)
                continue
              _spawn_fork(fork_mgr.interrupt(action.split(":", 1)[1]))
              continue
            if action.startswith(FORK_ACTION_PREFIXES):
              # Fork decisions are independent of the running main turn.
              from .guests import is_authorized_sender
              if operator_open_id and not is_authorized_sender(
                  msg.operator_id, operator_open_id, _member_roles):
                log.info("Ignoring unauthorized in-turn fork branch action "
                         "by %s", msg.operator_id)
                continue
              _spawn_fork(fork_mgr.branch_action(action, msg.message_id))
              continue
            if action.startswith(FORK_OPEN_PREFIX):
              # A `/forks` "▶ n" button clicked mid-turn. Bumping a branch
              # thread is independent of this turn, so it is never signalled.
              from .guests import is_authorized_sender
              if operator_open_id and not is_authorized_sender(
                  msg.operator_id, operator_open_id, _member_roles):
                log.info("Ignoring unauthorized in-turn fork open by %s",
                         msg.operator_id)
                continue
              _spawn_fork(fork_mgr.thread_action(
                action, msg.message_id, operator_open_id=msg.operator_id))
              continue
            if action == "effort_picker_submit" or action.startswith("effort_switch:"):
              _pending_msgs.append(msg)
              continue
            if action == "model_picker_submit":
              # Empty Submit click mid-turn — tell the user to pick a
              # model first so they're not left wondering why nothing
              # happened. Same response as outside the turn.
              await _send_response(
                channel, chat_id,
                "Pick a model from the dropdown before submitting.", db,
              )
              continue
            if action.startswith("model_switch:"):
              # Picker submitted mid-turn. Model switch needs an SDK
              # restart so it can't run inline. Append the original
              # card.action.trigger event (not a synthesised /model
              # text message) so _merge_pending routes it into
              # ``other_msgs`` and it survives the post-turn requeue
              # individually — a text synthesis here would get glued
              # together with any concurrent user replies and the
              # ``/model`` prefix would be lost.
              model_name = action.split(":", 1)[1].strip()
              if not model_name:
                continue
              from .guests import is_authorized_sender
              if operator_open_id and not is_authorized_sender(
                  msg.operator_id, operator_open_id, _member_roles):
                log.info(
                  "Ignoring unauthorized in-turn model picker submit by %s",
                  msg.operator_id,
                )
                continue
              _pending_msgs.append(msg)
              if autoesc:
                signal_detected = "autoesc"
                return
              continue
            if action.startswith("session_recall:"):
              # Recall button clicked mid-turn. Defer it: append the original
              # card.action event so _merge_pending requeues it and the
              # top-level handler runs the recall after this turn (recall
              # needs no SDK restart — it just injects a fresh turn).
              if action.split(":", 1)[1].strip():
                _pending_msgs.append(msg)
              continue
            continue
          if not _is_user_message_event(msg):
            log.info("Skipping during turn: unsupported event=%s", msg.event_type)
            continue
          if _ignore_user_sender(msg, bot_open_id, operator_open_id, _member_roles):
            continue
          # /fork sub-thread routing during a main turn — route the message
          # to its fork (concurrent, separate SDK client) instead of buffering
          # it as a main-turn pending message. Mirrors the top-level loop.
          if not msg.is_internal and _route_fork_message(msg):
            continue
          # Apply @mention filter so non-bot-directed chat doesn't get
          # pulled into the in-turn pending queue (mirrors the top-level
          # loop's filter). Recall + card.action.trigger handled above.
          addressed = not (need_mention and bot_open_id and _in_turn_filtered_out(
            msg, bot_open_id, _is_own_message))
          if _meeting_prompt(msg, addressed=addressed, explicit_only=voice_running) is not None:
            # Keep the original invitation or explicit request intact until
            # it can start its own model turn with the meeting context.
            _pending_msgs.append(msg)
            _pending_separate_ids.add(msg.message_id)
            continue
          msg_text = msg.text
          command_text = messages.strip_parent_quote(
            messages.strip_mentions(msg_text, [msg], bot_open_id=bot_open_id))
          handled, response = await commands.dispatch_message(command_text, ctx, internal=msg.is_internal)
          native_prompt = commands.native_prompt_command(command_text, agent)
          if not addressed and not _accepts_without_mention(msg, handled, native_prompt):
            log.info("Skipping during turn: not bot-directed (event=%s)",
                     msg.event_type)
            continue
          signal_text = messages.strip_parent_quote(msg_text)
          mentions = msg.mentions
          esc_follow_up = monitor.parse_esc(signal_text, mentions)
          if esc_follow_up is not None:
            if esc_follow_up:
              # `/esc <text>`: queue `<text>` as the next turn's input so
              # the requeue at the end of the esc handler picks it up.
              follow_msg = _command_follow_up(msg, esc_follow_up)
              _pending_msgs.append(follow_msg)
              await _ack_pending(follow_msg)
            signal_detected = "esc"
            return
          dissolve = monitor.is_dissolve(signal_text, mentions)
          if dissolve or monitor.is_exit(signal_text, mentions):
            # A stop mid-turn ends the daemon and every branch with it.
            name = "/dissolve" if dissolve else "/exit"
            live = fork_mgr.branch_labels()
            if live:
              await _send_response(
                channel, chat_id, commands.fork_guard_text(name, live), db)
              continue
            signal_detected = "dissolve" if name == "/dissolve" else "exit"
            return
          if handled and response and response.startswith("__queue__:"):
            queued_text = response.split(":", 1)[1]
            if queued_text:
              queued_msg = _command_follow_up(msg, queued_text)
              _pending_msgs.append(queued_msg)
              await _ack_pending(queued_msg)
            continue
          if handled and commands.is_inline_safe(response):
            await _dispatch_inline(response, msg)
            continue
          if handled or native_prompt is not None:
            # Deferred host and native commands need their original text.
            _pending_msgs.append(msg)
            _pending_separate_ids.add(msg.message_id)
            await _ack_pending(msg)
            if handled and autoesc:
              signal_detected = "autoesc"
              return
            continue
          if command_text:
            shell_shortcut = shell_command.parse_shell_shortcut(
              messages.strip_parent_quote(
                messages.strip_mentions_preserve_newlines(
                  msg_text, [msg], bot_open_id=bot_open_id)))
            if shell_shortcut is not None:
              try:
                response_text = await shell_manager.start(shell_shortcut)
                if response_text:
                  await _send_response(channel, chat_id, response_text, db)
                if msg.message_id:
                  await channel.add_reaction(msg.message_id, "DONE")
              except Exception as exc:
                log.warning("Shell shortcut during turn failed: %s", exc)
                if msg.message_id:
                  await channel.add_reaction(msg.message_id, "CROSS_MARK")
              continue
          steer_text = ""
          if (not autoesc and not msg.is_internal and coding_agent.supports_steering()
              and (meeting_tool is None or msg.sender_id == reply.sender_id)
              and (not voice_running
                   or (not msg.is_batch and msg.thread_id == reply.thread_id
                       and msg.msg_type in ("text", "post")))):
            steer_text = messages.strip_parent_quote(
              messages.strip_mentions_preserve_newlines(msg_text, [msg], bot_open_id=bot_open_id))
          await _run_followup(_handle_followup(msg, steer_text))
          if autoesc:
            signal_detected = "autoesc"
            return

      watcher = asyncio.create_task(_watch_signals())

      done_tasks, _ = await asyncio.wait(
        {sdk_task, watcher},
        return_when=asyncio.FIRST_COMPLETED,
      )
      # The turn is over (SDK finished, interrupted, or about to raise): the
      # final card write is already behind us or is about to happen, so no
      # tick may land after it. Every exit from the turn passes here.
      _elapsed_clock.finish(elapsed_task)

      if watcher in done_tasks and signal_detected:
        if signal_detected in ("esc", "stop", "autoesc"):
          if signal_detected == "autoesc":
            log.info("Auto-esc — interrupting SDK for new incoming message")
          else:
            log.info("Stop signal received — interrupting SDK")
          _turn_interrupt_phase = "stopping"
          status, _ = await asyncio.gather(
            _interrupt_and_drain(coding_agent, sdk_task), _show_stopping(),
          )
          if status == "clean":
            log.info("SDK turn interrupted cleanly")
          elif status == "aborted":
            # Turn cancelled its own reconnect loop (e.g. stop during a
            # #788 stale-leak-resume). Interrupt succeeded; daemon lives.
            log.info("SDK turn aborted by interrupt")
          await _settle_steers(stopped=True)
          if done_event is not None:
            await asyncio.to_thread(_on_event, done_event)
          await _update_interrupt_card("stopped")
          await _publish_voice_transcript()

        elif signal_detected in ("exit", "dissolve"):
          await _clear_ack()
          # The interrupt makes a turn that is inside ``run_turn_with_reconnect``
          # raise ``asyncio.CancelledError`` (the synthetic one from
          # SDKThread's retry loop). It is a BaseException, so the old
          # ``except Exception`` here let it escape to the loop-level handler,
          # which set running=False and tore the daemon down BEFORE
          # ``_dissolve_on_exit`` was assigned: /dissolve sent while a turn was
          # running stopped the daemon and left the group alive (2026-12-12,
          # oc_2c35c63a…). ``_interrupt_and_drain`` is the helper built for
          # exactly this — it swallows the TURN's cancellation and re-raises
          # only a cancellation of THIS task (a genuine shutdown).
          await _interrupt_and_drain(coding_agent, sdk_task)
          await _settle_steers(stopped=True)
          if signal_detected == "exit":
            await _publish_voice_transcript()
          if done_event is not None:
            await asyncio.to_thread(_on_event, done_event)
          if signal_detected == "dissolve":
            end_card = cards.build_card("Nemo — Dissolved",
                                        body="Agent stopped. Group will be dissolved.", color="red")
            _dissolve_on_exit = True
          else:
            end_card = cards.build_card("Nemo — Stopped", body="Agent stopped.", color="blue")
          await channel.send_card(chat_id, end_card)
          running = False
          break
      else:
        # SDK finished, cancel watcher
        watcher.cancel()
        try:
          await watcher
        except asyncio.CancelledError:
          pass  # expected on watcher cancel
        # Settle independently of the renderer and the SDK's own event loop.
        await _settle_steers(stopped=False)
        await _publish_voice_transcript()
        # Check for errors from run_turn (timeout, rate limit, SDK errors)
        try:
          sdk_task.result()
          if done_event is not None:
            await asyncio.to_thread(_on_event, done_event)
        except TimeoutError as exc:
          msg = "Timed out — SDK stopped responding. Context preserved, send another message to continue."
          if _turn_rate_limit_notice:
            msg = f"{msg}\n\n{_turn_rate_limit_notice}"
          await _handle_turn_error(
            msg, exc, channel, chat_id, db, session_id,
            _turn_card_ref, _turn_steps[_turn_active_start:], _turn_start,
          )
          _pending_pacing_hint = True
          await _clear_ack()
          _drain_deferred_to_pending()
          await _clear_pending_ack()
          _requeue_pending(_pending_msgs, channel, separate=_pending_separate_ids)
          continue
        except asyncio.CancelledError:
          # A turn can cancel ITSELF: SDKThread's retry loop raises a
          # synthetic CancelledError when an interrupt landed between
          # attempts (see _interrupt_and_drain). That says nothing about the
          # daemon — only a cancellation of THIS task does. Without this
          # branch it reached the loop-level handler and killed the daemon.
          if _cancellation_is_ours():
            raise
          log.warning("SDK turn cancelled itself — daemon continues")
          await _update_interrupt_card("stopped")
          await _clear_ack()
          _drain_deferred_to_pending()
          await _clear_pending_ack()
          _requeue_pending(_pending_msgs, channel, separate=_pending_separate_ids)
          continue
        except Exception as exc:
          try:
            await coding_agent.interrupt()
          except Exception as interrupt_exc:
            log.warning("SDK cleanup after turn error failed: %s", interrupt_exc)
          if await _handle_turn_error(
            str(exc), exc, channel, chat_id, db, session_id,
            _turn_card_ref, _turn_steps[_turn_active_start:], _turn_start,
          ):
            codex_upgrade.note_rendered_failure(exc)
          await _clear_ack()
          _drain_deferred_to_pending()
          await _clear_pending_ack()
          _requeue_pending(_pending_msgs, channel, separate=_pending_separate_ids)
          continue

      # Re-queue any messages consumed during the turn
      _drain_deferred_to_pending()
      await _clear_pending_ack()
      _requeue_pending(_pending_msgs, channel, separate=_pending_separate_ids)

    except KeyboardInterrupt:
      _elapsed_clock.finish(elapsed_task)
      running = False
    except asyncio.CancelledError:
      _elapsed_clock.finish(elapsed_task)
      log.warning("Loop cancelled (CancelledError)")
      running = False
    except Exception as e:
      log.error("Loop error: %s", e)
      # An escape past the turn's own cleanup must not leave the clock
      # repainting a working card forever.
      _elapsed_clock.finish(elapsed_task)
      try:
        err_card = cards.build_card("Error", body=f"```\n{str(e)[:500]}\n```", color="red")
        msg_id = await channel.send_card(chat_id, err_card)
        db.record_sent(msg_id, text=str(e), chat_id=chat_id)
      except Exception as e2:
        log.warning("Failed to send loop error card: %s", e2)
      await asyncio.sleep(5)

  codex_upgrade_task.cancel()
  for task in diagnostic_tasks | _diff_tasks:
    task.cancel()
  await asyncio.gather(
    codex_upgrade_task, *diagnostic_tasks, *_diff_tasks, return_exceptions=True,
  )
  if _meeting_transcript_tasks:
    _, pending_transcripts = await asyncio.wait(_meeting_transcript_tasks, timeout=5)
    for task in pending_transcripts:
      task.cancel()
    await asyncio.gather(*pending_transcripts, return_exceptions=True)
  # Cleanup — all threads are daemon, so fire-and-forget is safe.
  if _heartbeat_task:
    _heartbeat_task.cancel()
    try:
      await _heartbeat_task
    except asyncio.CancelledError:
      pass  # expected on shutdown cancel
  # Stop any live forks first (frees their SDK subprocesses + scratch dirs).
  await fork_mgr.shutdown()
  # Close SDK, event stream, and Lark API calls all concurrently
  loop = asyncio.get_event_loop()
  cleanup: list = [
    shell_manager.close(), coding_agent.stop(), channel.stop(),
    _watch_manager.close(),
  ]
  cleanup.append(channel.release_workspace())
  cleanup.append(channel.update_status(
    ctx.model, "stopped", agent, effort=_effort_tab_value(ctx.effort)))
  await asyncio.gather(*cleanup, return_exceptions=True)
  db.deactivate(session_id)
  db.close()
  if _dissolve_on_exit:
    try:
      await channel.dissolve_chat()
      log.info("Dissolved group %s", chat_id)
    except Exception as e:
      log.warning("Failed to dissolve group: %s", e)
  log.info("Agent stopped.")
  return 0
