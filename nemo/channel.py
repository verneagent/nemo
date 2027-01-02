"""Abstract Channel interface — how Nemo talks to the outside world.

A Channel handles all I/O with the user: receiving messages/actions,
sending cards and text, downloading media, and requesting permissions.

Lark is the first implementation. The core orchestration depends only
on this interface, not on Lark specifics.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol, TYPE_CHECKING

from .types import JsonObject
from .turn import VoiceTranscriptEvent

if TYPE_CHECKING:
  from .coding_agent import VoiceBridge

@dataclass(frozen=True)
class MeetingContext:
  text: str
  voice_url: str = ""


MeetingPrompt = Callable[[], Awaitable[MeetingContext | None]]


class MeetingVoiceTool(Protocol):
  @property
  def instruction(self) -> str: ...

  @property
  def bridge(self) -> VoiceBridge | None: ...

  async def reconfigure_wake(self, *, require_wake: bool) -> None: ...

  async def set_recording_only(
    self, enabled: bool, on_text: Callable[[str], None] | None = None, *,
    on_complete: Callable[[], None] | None = None,
    on_failure: Callable[[], None] | None = None,
  ) -> str | None:
    """Switch meeting mute and return any user-facing notice about transcription."""
    ...

  async def finish_recording(self) -> bool: ...


@dataclass
class PendingQuestion:
  """An in-flight AskUserQuestion call rendered inline in the working
  turn card. The action strings on the buttons follow
  ``askq:{nonce}:{qidx}:{oidx}`` so ``nemo.permissions._parse_askq_action``
  still parses them.

  ``answers`` maps the question index to the selected value: a label
  string for single-select questions, a list of labels for multi-select.
  ``multi_done`` tracks which multi-select questions have been
  finalised by the user clicking Submit.
  """

  questions: list[JsonObject] = field(default_factory=list)
  answers: dict[int, object] = field(default_factory=dict)
  nonce: str = ""
  multi_done: set[int] = field(default_factory=set)


@dataclass
class AnsweredQuestion:
  """A previously-answered question, rendered as a compact summary line
  near the top of the working / done turn card (``❓ <header> → ✅
  <answer>``). Persists in the turn card for the lifetime of the turn so
  the user can always see what they picked."""

  header: str = ""
  question: str = ""
  # str for single-select, list[str] for multi-select.
  answer: object = ""


def _noop_redraw() -> None:
  pass


@dataclass
class TurnCardCtx:
  """Per-turn state shared between the agent loop and tool handlers
  (e.g. the AskUserQuestion handler) that need to repaint the working
  turn card without owning it.

  The agent wires ``redraw`` to a thread-safe wrapper around
  ``_update_working`` and resets the rest of the fields at the start of
  every turn. Handlers mutate ``pending_question`` / ``answered_questions``
  and call ``redraw()`` to push their changes into the card.

  The default-constructed value is intentionally inert: ``redraw`` is a
  no-op and there is no card, so calling these on a Channel that hasn't
  been wired into a turn does nothing harmful — handlers can fall back
  to sending their own card if needed.
  """

  redraw: Callable[[], None] = field(default=_noop_redraw)
  pending_question: PendingQuestion | None = None
  answered_questions: list[AnsweredQuestion] = field(default_factory=list)
  # Non-empty once the agent has actually sent the working card. Handlers
  # use this to decide whether the embedded path is usable or whether
  # they need to fall back to a standalone card.
  turn_card_id: str = ""


@dataclass(frozen=True)
class CardRef:
  """Handle to a card the channel sent, returned by ``send_turn_card``.

  ``message_id`` is always present (the chat message carrying the card).
  ``card_id`` is non-empty only when the channel sent the card through the
  CardKit entity transport: the entity id is what element-level updates
  address (CARDKIT_PLAN.md §3.2). It must NEVER be PATCHed through the
  legacy message path — a legacy PATCH on an entity message destroys the
  entity's element structure (Phase 0 gate G1, verified live 2026-12-11),
  so a channel that receives an entity ref it cannot serve must refuse
  loudly rather than fall back.

  ``anchor`` is the message a REPLACEMENT card must reply to (a /fork
  branch's card is a threaded reply; a recovery that posted at the chat root
  would pull the card out of its thread). Empty means a plain chat send.
  """

  message_id: str
  card_id: str = ""
  anchor: str = ""


@dataclass
class MeetingTranscriptDelivery:
  """Delivery progress for one call, retained across rendering retries."""

  active_card: CardRef | None = None
  sealed_fragments: int = 0
  new_messages: list[str] = field(default_factory=list)


@dataclass
class ReplyDelivery:
  """Reply text by segment, or a card that already completed the turn."""
  parts: list[str]
  finalized_card: CardRef | None = None


@dataclass
class IncomingMessage:
  """A message or action received from the channel."""
  event_type: str = ""       # "message", "card_action", "reaction"
  chat_id: str = ""
  chat_type: str = ""        # "p2p" or "group"
  sender_id: str = ""
  message_id: str = ""
  msg_type: str = ""         # "text", "image", "file"
  text: str = ""
  mentions: list[dict[str, str]] = field(default_factory=list)
  image_key: str = ""
  file_key: str = ""
  file_name: str = ""
  parent_id: str = ""
  # Thread identifier in threaded chats (e.g. Lark topic groups). Empty
  # outside of topic/thread contexts.
  thread_id: str = ""
  create_time: str = ""
  # Card action fields
  action_value: JsonObject = field(default_factory=dict)
  action_tag: str = ""
  operator_id: str = ""
  raw: JsonObject = field(default_factory=dict)
  # True for messages synthesised by Nemo itself (e.g. /session recall
  # injection) rather than received from the channel. The main loop
  # bypasses the human-sender authorization + need_mention filters for
  # these so they reach the SDK as a normal turn.
  is_internal: bool = False
  # Original message text as shown by the channel, before prompt enrichment.
  display_text: str | None = None
  # A batch can mix messages from multiple senders under one display sender.
  is_batch: bool = False
  # Text explicitly submitted through /queue or /esc and requeued locally.
  is_command_follow_up: bool = False


class Channel(ABC):
  """Abstract channel for user I/O."""

  reply_format_hint: str = ""
  meeting_policy: str = ""

  # Per-turn turn-card state. The agent assigns a fresh TurnCardCtx at
  # the start of each turn; tool handlers (AskUserQuestion) read it to
  # request a card redraw. Annotated only — concrete subclasses are
  # responsible for creating their own instance in ``__init__`` so the
  # mutable state is not shared across channels.
  turn_ctx: TurnCardCtx

  @abstractmethod
  async def receive(self, timeout: float = 300) -> IncomingMessage | None:
    """Wait for the next incoming message/action. Returns None on timeout."""
    ...

  @abstractmethod
  def push_back(self, message: IncomingMessage) -> None:
    """Re-queue a message so it can be consumed again."""
    ...

  def meeting_request(self, message: IncomingMessage, text: str, *, addressed: bool,
                      allow_voice: bool = False, explicit_only: bool = False,
                      ) -> MeetingPrompt | None:
    """Prepare meeting context for an agent turn when the message asks to join."""
    return None

  def meeting_voice(self, url: str, *, require_wake: bool = False, doubao: bool = False) -> AbstractAsyncContextManager[MeetingVoiceTool] | None:
    """Provide the current turn with a tool for its resolved meeting."""
    return None

  async def update_meeting_transcript(
    self, source: IncomingMessage, url: str, started_at: float,
    segments: list[VoiceTranscriptEvent], drafts: list[VoiceTranscriptEvent], *,
    delivery: MeetingTranscriptDelivery, final: bool, incomplete: bool,
  ) -> None:
    """Render the latest transcript snapshot and record newly sent messages."""

  async def send_voice_text_reply(
    self, chat_id: str, source_message_id: str, text: str,
  ) -> AsyncIterator[tuple[str, str]]:
    """Deliver a text reply and yield each sent message and its text."""
    yield await self.send_text(chat_id, text), text

  async def set_codex_upgrade_badge(self, badge: str) -> None:
    """Refresh the runtime upgrade indicator, if the channel has one."""

  @abstractmethod
  async def send_card(self, chat_id: str, card: JsonObject) -> str:
    """Send an interactive card. Returns message_id."""
    ...

  @abstractmethod
  async def update_card(self, message_id: str, card: JsonObject) -> str:
    """Update (PATCH) an existing card message. Returns the effective
    message_id — normally the input, but implementations may return a
    different id if they had to send a replacement card (e.g. the
    original message is no longer editable). Callers tracking the card
    id should update their stored id to the returned value."""
    ...

  async def update_progress_card(self, message_id: str, card: JsonObject) -> str:
    """PATCH a PROGRESS (working-phase) card.

    Semantically weaker than ``update_card``: a progress card is re-rendered
    on every event, so a refresh may be DROPPED when the transport is
    transiently failing — the next refresh carries the same, newer state and
    nothing is lost. Implementations that cannot tell the difference keep the
    default (a full update). Returns the effective message id, like
    ``update_card``.
    """
    return await self.update_card(message_id, card)

  # --- Turn-card transport (CARDKIT_PLAN.md Stage A) ------------------------
  #
  # The agent talks to the turn card through these methods. The defaults
  # below are the minimal implementations a non-Lark channel gets for free;
  # ``LarkChannel`` overrides them with the CardKit entity transport, which
  # is the ONLY turn-card transport there (startup refuses without the
  # cardkit:card:write scope — see ``preflight.announce_cardkit_capability``).

  async def tick_entity_clock(
    self, ref: CardRef, title: str, *, preview: str | None = None,
    answer_summary: str = "",
  ) -> bool:
    """Refresh the timeline title, live preview and conversation-list summary."""
    del ref, title, preview, answer_summary
    return False

  async def send_turn_card(self, chat_id: str, card: JsonObject) -> CardRef:
    """Send a turn card and return the handle for later updates.

    Default: a plain card send — the returned ref carries only the
    message_id, so later ``update_turn_card`` calls take the legacy path.
    """
    message_id = await self.send_card(chat_id, card)
    return CardRef(message_id=message_id)

  async def update_turn_card(
    self, ref: CardRef, card: JsonObject, *, force: bool = False,
  ) -> CardRef:
    """Update a turn card; returns the effective handle.

    ``force=True`` marks a FINAL update (Done/Error) which must not be
    dropped; ``force=False`` a progress refresh which may be. Default:
    route to ``update_card`` / ``update_progress_card`` and return the
    effective message id (an implementation may replace the card and
    return a different id).

    An entity ref on a channel without the entity path is a programming
    error, not a runtime condition: the legacy PATCH would destroy the
    entity (G1), so this refuses instead of degrading silently.
    """
    if ref.card_id:
      raise ValueError(
        "update_turn_card got an entity card_id on a channel without the "
        "CardKit entity path — override update_turn_card, or send the card "
        "via send_turn_card on a channel that owns the entity")
    if force:
      message_id = await self.update_card(ref.message_id, card)
    else:
      message_id = await self.update_progress_card(ref.message_id, card)
    return CardRef(message_id=message_id)

  async def live_turn_answer(
    self, ref: CardRef, text: str, *, elapsed: int = 0,
  ) -> None:
    """Show the answer as it is actually being produced (Stage C).

    ``text`` is the accumulated answer text so far, fed from real model
    deltas (``AnswerDeltaEvent``). Implementations may coalesce updates and
    should show only the text already received. A channel whose card cannot
    grow in place simply returns.

    Never raises: the answer is still delivered by the Done card, so a
    failed live update must not fail the turn.
    """
    del ref, text, elapsed
    return None

  async def stream_turn_answer(
    self, ref: CardRef, text: str, *, elapsed: int = 0,
  ) -> CardRef:
    """Write the complete answer onto the turn card before the Done PUT.

    Called once per turn with the final answer. On an entity card this puts
    the text on the card immediately (Done follows and
    renders the same body); on a legacy card it is a no-op. It must not
    delay the Done card: with Stage C the text was already revealed live, and
    without a token stream the answer arrived complete — in both cases there
    is nothing to wait for.
    """
    del text, elapsed
    return ref

  async def stop_turn_answer_stream(self, ref: CardRef | None) -> None:
    """Close an active answer stream; safe to call at any time, never raises.

    Called on every card interaction while a turn is running so a click is
    never swallowed by an open stream (§3.3 invariant 4). Default: nothing
    to close.
    """
    return None

  @abstractmethod
  async def send_text(self, chat_id: str, text: str) -> str:
    """Send a plain text message. Returns message_id."""
    ...

  async def deliver_reply_artifacts(
    self, chat_id: str, parts: list[str], *, thread_anchor: str = "",
    source_message_id: str = "", working_dir: str = "", turn_card: CardRef | None = None,
  ) -> ReplyDelivery:
    """Deliver any separately marked content and return the reply to render."""
    return ReplyDelivery(parts)

  @abstractmethod
  async def download_image(
    self, message_id: str, image_key: str,
  ) -> str:
    """Download an image. Returns local file path."""
    ...

  @abstractmethod
  async def download_file(
    self, message_id: str, file_key: str, file_name: str = "",
  ) -> str:
    """Download a file. Returns local file path."""
    ...

  @abstractmethod
  async def add_reaction(self, message_id: str, emoji_type: str) -> str:
    """Add an emoji reaction to a message. Returns reaction_id."""
    ...

  @abstractmethod
  async def remove_reaction(self, message_id: str, reaction_id: str) -> None:
    """Remove a reaction (by the id ``add_reaction`` returned)."""
    ...

  @abstractmethod
  async def start(self) -> None:
    """Start the channel (connect, authenticate, etc.)."""
    ...

  @abstractmethod
  async def stop(self) -> None:
    """Stop the channel and release resources."""
    ...

  @abstractmethod
  async def get_bot_id(self) -> str:
    """Get the bot's user ID."""
    ...

  @abstractmethod
  async def get_chat_members(self, chat_id: str) -> list[JsonObject]:
    """Get members of a chat."""
    ...

  @property
  @abstractmethod
  def permission_active(self) -> bool:
    """Whether the permission bridge is currently consuming channel events."""
    ...

  @permission_active.setter
  @abstractmethod
  def permission_active(self, active: bool) -> None:
    """Set whether the permission bridge is currently consuming channel events."""
    ...

  def supports_threads(self) -> bool:
    """True if this channel can host sub-threads (for /fork branches).

    Default False; channels with native threading (Lark) override. The fork
    feature checks this before opening a branch.
    """
    return False

  async def send_text_in_thread(
    self, anchor_message_id: str, text: str,
  ) -> str:
    """Post plain text as a threaded reply; returns the message id.

    The last-resort delivery path for a /fork branch: when its only card
    transport fails at Done, the answer still has to reach the user — and it
    must land in the branch, not at the chat root. Only meaningful when
    ``supports_threads()`` — default raises.
    """
    raise NotImplementedError("channel does not support threads")

  async def send_card_in_thread(
    self, anchor_message_id: str, card: JsonObject,
  ) -> tuple[str, str]:
    """Send a card as a threaded reply anchored at ``anchor_message_id``.

    Returns ``(message_id, thread_id)``. ``thread_id`` is the stable routing
    key for the sub-thread (every later message in it carries the same id).
    Only meaningful when ``supports_threads()`` — default raises.
    """
    raise NotImplementedError("channel does not support threads")

  async def send_turn_card_in_thread(
    self, anchor_message_id: str, card: JsonObject,
  ) -> tuple[CardRef, str]:
    """Send a TURN card as a threaded reply; returns ``(ref, thread_id)``.

    The threaded twin of ``send_turn_card``: a /fork branch's cards must land
    inside its sub-thread, and they must use the same transport the main turn
    uses, or one chat shows two different card shapes. Default: the legacy
    threaded send (the ref carries only the message_id). Channels with an
    entity transport override this to create + send an entity.
    """
    message_id, thread_id = await self.send_card_in_thread(
      anchor_message_id, card)
    return CardRef(message_id=message_id), thread_id

  async def update_workspace_tag(self, project_dir: str) -> None:
    """Update the workspace tag for the current chat. No-op by default."""
    pass
