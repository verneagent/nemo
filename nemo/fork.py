"""`/fork` and `/consult` — isolated, multi-turn, tool-enabled sub-threads.

A branch continues the current conversation in a Lark sub-thread. Each branch
is its own `CodingAgent` (own SDK subprocess) plus a fixed thread anchor.
`/fork` is writable and runs in its own snapshot of the project
(`nemo.fork_workspace`): a git worktree on `nemo/fork-<id>`. By default the
branch inherits the parent session's settings (same permission mode, same
sandbox), so the live project is read-only to it only by instruction;
`/fork --isolated` re-enables the OS sandbox + edit guard, which enforce that.
`/consult` is the read-only branch: same context and tools, no workspace, no
writes.

Messages that land in a fork's thread are routed here and run as concurrent
turns: different forks and the main conversation each have their own SDK
client, so their turns overlap freely; turns *within one fork* are serialized
by a per-fork lock. Closing a fork commits its snapshot (daemon-side, since
the fork's sandbox may block git writes), removes the worktree, and reports
the surviving branch to the user — merges are never automatic.

This module owns all fork lifecycle + card rendering so `agent.py` stays
orchestration-only: it just asks `ForkManager` to open / route / close.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable

from . import cards, fork_workspace, turn_cards
from .channel import CardRef, Channel
from .coding_agent import (
  CodingAgent, ForkWorkspaceSpec, SteerReceipt, unknown_steer_message,
)
from .turn import (
  AnswerDeltaEvent, AnswerEvent, DoneEvent, ErrorEvent, ProgressEvent,
  TurnEvent,
)
from .types import JsonObject
from .watches import MAX_WATCH_WAKE_TURNS, Watch, watch_done_prompt

log = logging.getLogger(__name__)

# Cap concurrent forks: each open fork holds a live SDK subprocess and a
# project snapshot. Past this, /fork declines until one is closed (/fork
# close) or the session is cleared.
_MAX_FORKS = 3

# Files listed verbatim on the close card; the rest are summarised.
_CLOSE_CARD_MAX_FILES = 15

# Appended to every DEFERRED close card (the worktree is kept until the
# Merge/Discard decision lands). One string so the two body shapes that can
# carry it — the normal one and the "commit landed but `git diff` could not
# list the files" one — cannot say different things.
_DEFERRED_CLOSE_NOTE = (
  "The worktree stays at `{path}` until you merge or discard (a daemon "
  "restart reclaims it; the branch survives). You can retry a failed merge.")


# Host-supplied hooks for daemon-owned watches (nemo/watches.py). A DEFAULT
# (`inherit`) branch may arm watches: `arm_watch(sess, tool_input)` spawns a
# daemon-owned process scoped to this branch (its thread + worktree), and
# `stop_watches(thread_id)` kills the branch's live watches when it closes.
WatchArmer = Callable[
  ["ForkSession", dict[str, object]], Awaitable[tuple[bool, str]]]


def _default_fork_root(chat_id: str) -> str:
  safe = re.sub(r"[^A-Za-z0-9_.-]", "_", chat_id) or "chat"
  return os.path.join(os.path.expanduser("~"), ".nemo", "forks", safe)


def _new_fork_id() -> str:
  return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


# There is deliberately NO link into a branch's thread on the listing card.
# Measured live on Lark (international) on 2026-12-21 across ~8 rounds of
# diagnostic cards: `client/thread/open` is dead in every form, and
# `client/chat/open?openChatId=…` is a silent no-op whenever the target chat IS
# the chat rendering the card — which is every `/forks` card (it only shows a
# "加载中" toast and does nothing). The `fork_open:` BUTTON is the way in.


def _short_path(path: str) -> str:
  """A path as the user knows it: `$HOME` collapsed to `~`."""
  home = os.path.expanduser("~")
  if path == home:
    return "~"
  if path.startswith(home + os.sep):
    return "~" + path[len(home):]
  return path


def _mention_at(open_id: str) -> str:
  """`<at user_id="…"></at> ` for a real open_id, "" for anything else.

  The operator id comes off a relay payload, so it is checked against the
  open_id shape before it is spliced into message markup.
  """
  if re.fullmatch(r"ou_[A-Za-z0-9]+", open_id):
    return f'<at user_id="{open_id}"></at> '
  return ""


# Close-card buttons fire a card action whose ONLY surviving field on the way
# back is its ``action`` string (the relay forwards ``value["action"]`` as the
# message text and drops every other key), and the click arrives after the
# session is gone — possibly after a daemon restart. So the action must carry
# everything needed to act: project + branch, base64'd into one token.
_BRANCH_ACTIONS = ("fork_merge", "fork_drop")
_BRANCH_ACTION_PREFIXES = tuple(f"{kind}:" for kind in _BRANCH_ACTIONS)


def encode_branch_action(
  kind: str, project: str, branch: str, target: str,
) -> str:
  """``fork_merge:<token>`` / ``fork_drop:<token>`` for a close-card button.

  The payload is always three lines — project, branch, target — where
  ``target`` is what the merge was promised to land in (a branch name,
  ``@detached:<commit>``, or "" for a drop). Every token names its format,
  so a token from an older build simply fails to decode instead of being
  executed with the verification silently skipped.
  """
  raw = "\n".join([project, branch, target]).encode("utf-8")
  token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
  return f"{kind}:{token}"


def decode_branch_action(action: str) -> tuple[str, str, str, str] | None:
  """Inverse of ``encode_branch_action``; None for anything else.

  Exactly three lines are required. A two-line token was written by an older
  build, does not carry a verifiable destination, and is REJECTED — merging
  into whatever is checked out at click time is the surprise this token
  format exists to prevent.
  """
  kind, _, token = action.partition(":")
  if kind not in _BRANCH_ACTIONS or not token:
    return None
  try:
    padded = token + "=" * (-len(token) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
  except (ValueError, UnicodeDecodeError) as e:
    log.warning("fork: undecodable branch action %r: %s", action[:80], e)
    return None
  parts = raw.split("\n")
  if len(parts) != 3 or not parts[0] or not parts[1]:
    if len(parts) == 2:
      log.warning(
        "fork: ignoring a branch action from an older build (no target): %r",
        action[:80])
    return None
  return kind, parts[0], parts[1], parts[2]


# A `/forks` entry also carries a BUTTON, because the applink above is a no-op
# from inside the chat that posts it (measured 2026-12-21) — so a link alone
# cannot be the way IN. Tapping the button makes the daemon post a line into
# that branch's thread, which bumps the thread's reply count in the group: the
# cue is native, and the second tap is a real one.
#
# Same transport as the close-card buttons for the same reasons — the click
# arrives with ONLY its `action` string (the relay forwards `value["action"]`
# as the message text) and long after the card was posted, so the token
# carries the branch's identity.
FORK_OPEN_PREFIX = "fork_open:"

# How much of an entry's NAME a button caption may show. The full name is in
# the body directly above the button, keyed by the same number (a Lark button
# caption is one clipped line — see cards._ASKQ_BUTTON_LABEL_COLUMNS).
_BUTTON_NAME_COLUMNS = 18


def encode_thread_action(label: str, root_msg_id: str, thread_id: str) -> str:
  """``fork_open:<token>`` — the `/forks` "enter this branch" button."""
  raw = "\n".join([label, root_msg_id, thread_id]).encode("utf-8")
  token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
  return FORK_OPEN_PREFIX + token


def decode_thread_action(action: str) -> tuple[str, str, str] | None:
  """Inverse of ``encode_thread_action``; None for anything else.

  Exactly three lines, all required: the label is what the nudge names, the
  root message is what the reply is anchored to, and the thread id is the
  routing key (kept so a log line or a later link can tell two branches
  apart without resolving either message).
  """
  kind, _, token = action.partition(":")
  if kind != "fork_open" or not token:
    return None
  try:
    padded = token + "=" * (-len(token) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
  except (ValueError, UnicodeDecodeError) as e:
    log.warning("fork: undecodable open action %r: %s", action[:80], e)
    return None
  parts = raw.split("\n")
  if len(parts) != 3 or not parts[1] or not parts[2]:
    log.warning("fork: malformed open action %r", action[:80])
    return None
  return parts[0], parts[1], parts[2]


def merge_button_label(target: str) -> str:
  """``合并到 <branch>`` — the NAME, never the ambiguous "当前分支".

  "当前分支" was read as "the fork's own branch", and the two answers differ:
  this merges the fork's branch INTO whatever the project has checked out.
  A detached checkout has no branch name to promise: name its state instead,
  rather than a direction the user cannot check.
  """
  if not target:
    return "合并（目标未指定）"
  if target.startswith(fork_workspace.DETACHED_TARGET_PREFIX):
    return "合并到游离 HEAD"
  return f"合并到 {target}"


@dataclass
class _ForkInput:
  prompt: str
  message_id: str
  prompt_summary: str = ""
  run_as_turn: bool = True
  watch_wake: bool = False
  receipt: SteerReceipt | None = None
  get_id: str = ""
  previous_answer: str = ""


@dataclass
class _ForkSteering:
  seq: int
  followups: list[_ForkInput] = field(default_factory=list)
  attempted: int = 0
  accepting: bool = True
  saw_tool: bool = False
  task: asyncio.Task[None] | None = None


@dataclass
class ForkSession:
  """One live fork: its agent, workspace, Lark sub-thread, and turn lock."""
  agent: CodingAgent
  root_msg_id: str          # the thread's root card (reply anchor)
  thread_id: str            # routing key — every message in the thread has it
  chat_id: str              # parent chat (for the stop button's value)
  prompt0: str              # the opening prompt (for the root card)
  # The message the root card was posted in reply to. Lark derives a thread
  # from THAT message, so this is the collision key a second `/fork` can be
  # checked against before anything is created (the thread id only arrives
  # after the root card is sent).
  anchor_msg_id: str = ""
  fork_id: str = ""
  workspace: "fork_workspace.ForkWorkspace | None" = None
  # What the branch agent was started with — `/clear` reconnects it with the
  # same project/model and no session id (a blank transcript).
  project_dir: str = ""
  model: str = ""
  # True for /fork (writable worktree), False for /consult (read-only).
  writable: bool = True
  # `/fork --isolated`: the branch runs in the OS sandbox with edits confined
  # to its checkout. The DEFAULT branch inherits the parent session's
  # settings instead (see ForkWorkspaceSpec.full_access), so it is recorded
  # here only to label the branch honestly.
  isolated: bool = False
  # `/fork close` was accepted: the agent is stopped, the branch is committed,
  # and the worktree is KEPT until the Merge/Discard card is answered. A
  # message in the thread is answered with a notice instead of a model turn
  # (the model process is gone), and a second `/fork close` re-posts the card.
  closing: bool = False
  # A queued close refuses inputs while the owning agent is still counted as live.
  close_requested: bool = False
  lock: asyncio.Lock = field(default_factory=asyncio.Lock)
  ack_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
  steering: _ForkSteering | None = None
  pending_clears: int = 0
  # Set by ForkManager.interrupt so the in-flight turn renders "stopped"
  # instead of "done"; reset at the start of each turn.
  interrupt_requested: bool = False
  # The active turn's renderer (for interrupt to PATCH the card + read state);
  # None between turns.
  renderer: "_ForkRenderer | None" = None
  # Monotonic turn counter, and the seq of the turn currently holding the
  # lock (0 between turns). `/esc <text>` pins its interrupt to the seq it
  # saw, so an interrupt that arrives after that turn ended is dropped
  # instead of killing the follow-up turn.
  turn_seq: int = 0
  active_seq: int = 0
  # Consecutive turns started by a finished watch's wake-up (reset by any
  # real user message, like the main chat's IdleTurnBudget). An instantly
  # ending watch must not ping-pong with its own wake-up forever.
  watch_wake_turns: int = 0
  # The queued message's OneSecond pending ack (mirrors the main loop's
  # `_pending_ack_*`): moved to the latest queued message and removed when
  # the next turn starts.
  pending_ack_msg_id: str = ""
  pending_ack_reaction_id: str = ""


@dataclass(frozen=True)
class ForkInfo:
  """One `/forks` row — everything the listing shows about a branch.

  A frozen snapshot on purpose: the listing is rendered while branch turns run
  concurrently, and a live ``ForkSession`` mutates under it (``closing`` flips,
  the agent is stopped, the workspace is reclaimed). The card must describe ONE
  state, so the read happens here and the rendering happens after.
  """

  fork_id: str
  thread_id: str
  root_msg_id: str
  # The message the thread was opened FROM — the link target, because a thread
  # has no applink of its own on Lark and landing on its root message is the
  # closest thing to "open the thread".
  anchor_msg_id: str
  chat_id: str
  branch: str            # "" for a branch with no worktree
  worktree: str          # "" once the workspace is gone
  project: str
  base: str
  writable: bool
  isolated: bool
  closing: bool
  prompt0: str
  # A branch a PREVIOUS daemon left behind: its commits are on the branch, the
  # worktree was reclaimed on startup, and the Lark thread has no live model
  # session. Listed (and pointed at git) instead of vanishing from `/forks`.
  dormant: bool = False


_LISTING_PROMPT_CHARS = 70

# -- persisted branch records ------------------------------------------------
#
# The branch is the durable artifact of a `/fork` (its commits survive any
# daemon restart) while the `ForkSession` — the agent subprocess, the Lark
# thread route — lives only in memory. Recording each writable branch under
# the fork root lets `/forks` name the branches a previous daemon left behind
# instead of reporting "No open branches" while their work sits on git. Rows
# are validated against git on read (a branch deleted or merged by hand is
# pruned), so the file can never list a branch that does not exist.

_REGISTRY_NAME = "branches.json"


def _registry_path(root: str) -> str:
  return os.path.join(root, _REGISTRY_NAME)


def _row_str(row: JsonObject, key: str) -> str:
  value = row.get(key)
  return value if isinstance(value, str) else ""


def _load_registry(root: str) -> list[JsonObject]:
  path = _registry_path(root)
  try:
    with open(path, encoding="utf-8") as f:
      data = json.load(f)
  except FileNotFoundError:
    return []
  except (OSError, ValueError) as e:
    log.warning("fork registry: cannot read %s: %s", path, e)
    return []
  rows = data.get("branches") if isinstance(data, dict) else None
  if not isinstance(rows, list):
    log.warning("fork registry: %s has no branches list", path)
    return []
  return [row for row in rows if isinstance(row, dict)]


def _save_registry(root: str, rows: list[JsonObject]) -> None:
  """Write the registry atomically (tmp + replace): a half-written file would
  read as "no branches" and hide every persisted branch."""
  path = _registry_path(root)
  tmp = f"{path}.tmp.{os.getpid()}"
  try:
    os.makedirs(root, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
      json.dump({"branches": rows}, f, ensure_ascii=False)
    os.replace(tmp, path)
  except OSError as e:
    log.warning("fork registry: cannot write %s: %s", path, e)
    try:
      os.remove(tmp)
    except FileNotFoundError:
      pass
    except OSError as e2:
      log.warning("fork registry: could not remove %s: %s", tmp, e2)


def _info_from_session(sess: ForkSession) -> ForkInfo:
  """The listing snapshot of one live session."""
  ws = sess.workspace
  return ForkInfo(
    fork_id=sess.fork_id,
    thread_id=sess.thread_id,
    root_msg_id=sess.root_msg_id,
    anchor_msg_id=sess.anchor_msg_id,
    chat_id=sess.chat_id,
    branch=ws.branch if ws is not None else "",
    worktree=ws.path if ws is not None else "",
    project=ws.project if ws is not None else sess.project_dir,
    base=ws.base if ws is not None else "",
    writable=sess.writable,
    isolated=sess.isolated,
    closing=sess.closing,
    prompt0=sess.prompt0,
  )


def _registry_row(info: ForkInfo) -> JsonObject:
  return {
    "fork_id": info.fork_id,
    "thread_id": info.thread_id,
    "root_msg_id": info.root_msg_id,
    "anchor_msg_id": info.anchor_msg_id,
    "chat_id": info.chat_id,
    "branch": info.branch,
    "project": info.project,
    "base": info.base,
    "isolated": info.isolated,
    "prompt0": info.prompt0,
  }


def _info_from_row(row: JsonObject) -> ForkInfo | None:
  branch = _row_str(row, "branch")
  project = _row_str(row, "project")
  thread_id = _row_str(row, "thread_id")
  if not branch or not project or not thread_id:
    return None
  isolated = row.get("isolated")
  return ForkInfo(
    fork_id=_row_str(row, "fork_id"),
    thread_id=thread_id,
    root_msg_id=_row_str(row, "root_msg_id"),
    anchor_msg_id=_row_str(row, "anchor_msg_id"),
    chat_id=_row_str(row, "chat_id"),
    branch=branch,
    worktree="",
    project=project,
    base=_row_str(row, "base"),
    writable=True,
    isolated=isolated if isinstance(isolated, bool) else False,
    closing=False,
    prompt0=_row_str(row, "prompt0"),
    dormant=True,
  )


def _opened_at(fork_id: str) -> str:
  """`20261220-230622-837b2d` → `12-20 23:06`.

  The id IS the creation timestamp (``_new_fork_id``), which is the only time
  the session records — ``ForkSession`` keeps no clock, and reading it back out
  of the workspace meta would miss every branch whose worktree is already gone.
  """
  m = re.match(r"^\d{4}(\d{2})(\d{2})-(\d{2})(\d{2})", fork_id)
  return f"{m.group(1)}-{m.group(2)} {m.group(3)}:{m.group(4)}" if m else ""


def _entry_name(info: ForkInfo) -> str:
  """How one branch is NAMED on its own row — and on its button.

  A writable branch is named by its git branch, the artifact the user reviews
  and merges (``fork_id`` when its workspace is already gone). A consult has
  no branch and no worktree, so its opening prompt is the only identity it
  has — the same text its row shows.
  """
  if info.writable:
    return info.branch or info.fork_id
  return " ".join(info.prompt0.split()) or "consult"


def _grouped(infos: list[ForkInfo]) -> tuple[list[ForkInfo], list[ForkInfo]]:
  """``(forks, consults)`` in listing order — the ONE place the split lives.

  Both the markdown body and the button row derive their numbering from here,
  so a button can never point at a number the body does not show.
  """
  return [i for i in infos if i.writable], [i for i in infos if not i.writable]


def _numbered(infos: list[ForkInfo]) -> list[tuple[int, ForkInfo]]:
  """``(number, info)`` for every entry, numbered GLOBALLY across sections.

  Per-section numbering (1..n, then 1..m) read fine in the body but made the
  buttons ambiguous: two rows labelled ``1.`` in one card, one button each.
  One numbering scheme the body and the buttons share is worth a consult
  being called ``4.`` instead of ``1.``.
  """
  forks, consults = _grouped(infos)
  return list(enumerate([*forks, *consults], 1))


def _button_name(info: ForkInfo) -> str:
  """The SHORT identity a `/forks` button caption shows — not ``_entry_name``.

  Every writable branch is named ``nemo/fork-<fork_id>``, so clipping the full
  name to one line kept the shared prefix and threw away the only part that
  differs: two branches both read ``nemo/fork-2026…``. The fork id's date-time
  head is that part, and it is the SAME string the body's "opened …" cue shows
  — so the button and the row it belongs to agree by construction.
  """
  when = _opened_at(info.fork_id)
  return when or _entry_name(info)


def _listing_button(n: int, info: ForkInfo) -> tuple[str, str, str] | None:
  """One entry's button: ``(caption, action, style)``, or None when the entry
  has no thread to jump to (a branch adopted from git carries no thread id).

  The caption is a MARKER plus a clipped short name, never the entry's text:
  Lark renders a button on one clipped line, so the number is what ties it
  back to its numbered row (the split AskUserQuestion already uses — full text
  in the body, short marker on the button). The TOKEN keeps the full name: the
  nudge it posts must be able to say which branch it landed in.
  """
  root = info.root_msg_id or info.anchor_msg_id
  if not root or not info.thread_id:
    return None
  name = _entry_name(info)
  return (
    f"▶ {n} · {cards.clip_display(_button_name(info), _BUTTON_NAME_COLUMNS)}",
    encode_thread_action(name, root, info.thread_id),
    "default",
  )


def build_listing_card(infos: list[ForkInfo], chat_id: str = "") -> JsonObject:
  """The `/forks` card: one compact row per branch, plus its "▶ n" button.

  The button is the way into a branch's thread (see the note above: no
  applink can navigate inside the chat that renders the card). Every row says
  where the branch came from — base commit, open time, and the project ONLY
  when the listing spans more than one project (a chat can `/cd` and fork from
  several, but repeating the one path on every row is noise).
  """
  buttons = [
    button for n, info in _numbered(infos)
    if (button := _listing_button(n, info)) is not None
  ]
  return cards.build_card(
    "🍴 Branches in this chat", body=fork_listing_markdown(infos),
    color="blue", buttons=buttons, chat_id=chat_id)


def _thread_nudge(label: str, mention_open_id: str = "") -> str:
  """The single line a `/forks` button posts into a branch's thread.

  Mentions the clicker (when the relay gave us their open_id) so Lark surfaces
  an unread cue on the thread in the group — the whole job of this message is
  to make the thread findable from the card it was clicked on.
  """
  return f"{_mention_at(mention_open_id)}📍 `{label}` — bumped from `/forks`."


def _listing_entry(
  n: int, info: ForkInfo, *, show_project: bool = True,
) -> list[str]:
  """One branch as a list of PARAGRAPHS — name/state, origin, prompt.

  Separate paragraphs, joined with blank lines by the caller: an inline
  ``<font>`` may not span a blank line (Lark leaks a bare ``</font>``), and two
  entries must never merge into one paragraph.

  ``show_project`` is False when every row comes from the same project: the
  path then repeats the chat's own context on every line and is dropped, while
  the base commit and open time stay.
  """
  if info.dormant:
    state, color = "committed — session ended", "grey"
  elif info.closing:
    state, color = "closed, awaiting Merge/Discard", "orange"
  else:
    state, color = "live", "green"
  tag = f"<font color='{color}'>{state}</font>"
  if info.writable:
    # Not "writable" — the section header already says it, and repeating it on
    # every row buried the one qualifier that IS per-branch.
    qualifier = "sandboxed, " if info.isolated else ""
    head = f"**{n}.** `{_entry_name(info)}` — {qualifier}{tag}"
  else:
    # A consult has no branch and no worktree, so there is nothing to name it
    # by; its opening prompt (below) is the identity.
    head = f"**{n}.** {tag}"
  blocks = [head]
  origin = ""
  if show_project and info.project:
    origin = f"from `{_short_path(info.project)}`"
    if info.base:
      origin += f" @ {info.base[:7]}"
  elif info.base:
    origin = f"base {info.base[:7]}"
  when = _opened_at(info.fork_id)
  if when:
    origin = f"{origin} · opened {when}" if origin else f"opened {when}"
  if origin:
    blocks.append(f"<font color='grey'>{origin}</font>")
  # The worktree only for a CLOSED branch: a live one is entered through its
  # thread, while a closed one is a directory the user may want to inspect
  # before answering its card — and it is the only place that work exists.
  if info.worktree and info.closing:
    blocks.append(f"<font color='grey'>worktree `{info.worktree}`</font>")
  # A dormant branch has no card to click and no live thread to answer in, so
  # its row names the two git commands that finish it.
  if info.dormant and info.branch:
    blocks.append(
      f"<font color='grey'>merge: `git merge --no-ff {info.branch}` · "
      f"drop: `git branch -D {info.branch}`</font>")
  prompt = " ".join(info.prompt0.split())
  if len(prompt) > _LISTING_PROMPT_CHARS:
    prompt = prompt[:_LISTING_PROMPT_CHARS].rstrip() + "…"
  if prompt:
    # The branch's opening prompt is what tells two same-shaped branches
    # apart at a glance.
    blocks.append(f"<font color='grey'>{prompt}</font>")
  return blocks


def fork_listing_markdown(infos: list[ForkInfo]) -> str:
  """The `/forks` card body: one short block per branch, grouped by kind.

  The two kinds are SECTIONS, not a flag on each row: `/fork` and `/consult`
  differ in what they can do to the project (a worktree you merge, or nothing
  to merge) and in how you end them, so one interleaved list made a consult
  look like a fork you had forgotten to close. A kind with no branches gets no
  header at all — an empty section is noise. Each row carries its origin:
  base commit + open time, plus the project ONLY when the listing spans more
  than one project (that is when ``from`` actually disambiguates rows; on a
  single-project chat it just repeated the current directory on every line).
  """
  if not infos:
    return (
      "**No open branches** here.\n\n"
      "`/fork <prompt>` — writable, own git worktree. "
      "`/consult <prompt>` — read-only. Both are multi-turn; `/fork close` ends one.")
  forks, consults = _grouped(infos)
  numbers = {info: n for n, info in _numbered(infos)}
  show_project = len({info.project for info in infos if info.project}) > 1
  blocks: list[str] = []
  if forks:
    blocks.append(f"**Forks ({len(forks)})** · writable, own git worktree")
    for info in forks:
      blocks.extend(_listing_entry(
        numbers[info], info, show_project=show_project))
  if consults:
    blocks.append(f"**Consults ({len(consults)})** · read-only, no branch to merge")
    for info in consults:
      blocks.extend(_listing_entry(
        numbers[info], info, show_project=show_project))
  if any(i.closing for i in infos):
    blocks.append(
      "Closed branch: answer its Merge/Discard card, or `/fork close` in its "
      "thread to re-post it.")
  if any(i.dormant for i in infos):
    blocks.append(
      "A branch whose session ended with a daemon restart still holds its "
      "committed work: merge or delete it with git and `/forks` stops "
      "listing it.")
  return "\n\n".join(blocks) + "\n"


class _ForkRenderer:
  """Renders one fork turn's cards into the fork's sub-thread.

  A fork is a turn like any other, so it renders through the SAME builder as
  the main turn: ``cards.build_working_card`` — the entity card (no header,
  live answer streaming, per-second clock in the timeline title). Card I/O
  goes through the turn-card API (``send_turn_card_in_thread`` /
  ``update_turn_card`` / ``live_turn_answer`` / ``tick_entity_clock``),
  which owns the per-message write lock and the degradation policy. There is
  one transport; nothing here chooses between two.

  Before this, the renderer built ``build_turn_card`` and called
  ``update_card`` directly, so every branch card carried the legacy grey
  header even in a chat whose main turn was on the entity transport
  (2026-12-13, oc_9d7ad8e2…).

  The stop button is FORK-SCOPED — its action is ``fork_stop:<thread_id>`` so
  a click interrupts this fork's turn, not the main one. ``on_event`` runs on
  the fork's SDK thread, so channel calls are marshalled onto the main loop
  via run_coroutine_threadsafe (mirrors the main turn's ``_await_channel``).
  """

  def __init__(self, channel: Channel, sess: ForkSession,
               loop: asyncio.AbstractEventLoop,
               clear_ack: Callable[[], Awaitable[None]] | None = None,
               *, prompt_summary: str = ""):
    self._ch = channel
    self._sess = sess
    self._loop = loop
    # Clears the message's THINKING reaction once the working card exists —
    # same point the main turn drops its ack (`_ensure_card` → `_clear_ack`).
    self._clear_ack = clear_ack
    self._prompt_summary = prompt_summary
    self._steps: list[cards.ThinkingStep] = []
    self.has_tool_calls = False
    self.steer_answers: list[str] = []
    # The EFFECTIVE handle to the working card: an entity card carries a
    # card_id, and the channel may replace it (degradation) — so this, not
    # the first message id, is what later updates use.
    self._card_ref: CardRef | None = None
    # Rollover state (mirrors the main turn): the current card renders only
    # ``_steps[_active_start:]``. When it hits the element/byte cap the old
    # card is frozen as "Earlier progress" and a fresh one is sent in the
    # branch thread.
    self._active_start = 0
    self._part = 1
    self._start = time.time()
    self._current_tool = ""
    # The tool shown in the status line RIGHT NOW ("" once the turn moves on
    # to thinking/answering). Same split as the main turn: the stop card
    # keeps the last tool, the live status line must not.
    self._status_tool = ""
    # What the preview shows right now: the streaming answer, or the grey
    # tail of the newest thinking block while the model reasons.
    self._preview = ""
    # The live-reveal buffer + coalescing watermark, shared with the main
    # turn (same rules, different paint callback).
    self._live = turn_cards.LiveAnswer()
    self._last_progress_patch = 0.0
    self._clock: turn_cards.ElapsedClock | None = None

  @property
  def card_id(self) -> str:
    return self._card_ref.message_id if self._card_ref is not None else ""

  @property
  def start(self) -> float:
    return self._start

  def _elapsed(self) -> int:
    return int(time.time() - self._start)

  def _adopt(self, expected: CardRef | None, actual: CardRef) -> None:
    """Adopt a replacement handle, unless another writer beat us to it.

    ``self._card_ref`` is written from the fork's SDK thread
    (``_update_working`` / the Done render) and from the main loop
    (``render_stopping`` / ``render_final``). A write that STARTED with ref
    A must not overwrite a replacement ref B that landed while it was in
    flight: the stale A points at an entity the channel has already popped,
    so the next update would recover AGAIN and post a duplicate branch card.
    """
    if self._card_ref is expected:
      self._card_ref = actual

  def _await(self, coro: Awaitable[object]) -> object:
    return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

  def _progress_card(self, phase: str = "working") -> JsonObject:
    steps = self._steps[self._active_start:]
    if phase == "working":
      return cards.build_working_card(
        steps=steps,
        elapsed=self._elapsed(),
        has_tool_calls=self.has_tool_calls,
        current_tool=self._status_tool,
        chat_id=self._sess.chat_id,
        summary=self._live.summary or self._prompt_summary,
        stop_action=f"fork_stop:{self._sess.thread_id}")
    # stopping / stopped / error are terminal phase renders: they carry no
    # answer element, so the entity transport degrades them to one whole PUT.
    # A full rebuild at the END of a turn cannot disturb a live panel.
    return cards.build_turn_card(
      phase, steps=steps, current_tool=self._current_tool,
      elapsed=self._elapsed())

  def stopped_card(self) -> JsonObject:
    return cards.build_turn_card(
      "stopped", steps=self._steps[self._active_start:],
      elapsed=self._elapsed())

  def _ensure_card(self) -> None:
    if self._card_ref is not None:
      return
    if self._clear_ack is not None:
      try:
        self._await(self._clear_ack())
      except Exception as e:
        log.debug("fork: failed to clear ack reaction: %s", e)
    try:
      ref, _ = self._await(
        self._ch.send_turn_card_in_thread(
          self._sess.root_msg_id, self._progress_card()))
      self._adopt(None, ref)
    except Exception as e:
      log.warning("fork: failed to create working card: %s", e)

  def _update_working(self, force: bool = False) -> None:
    """Refresh the working card (progress: disposable and coalesced).

    ``force`` is only the LOCAL throttle override (a first event must paint
    immediately). The channel write is ALWAYS a progress write
    (``force=False``), exactly like the main turn: a working card is never
    final, so it may be dropped during an edge block and must never be
    marked finished (doing so would stop the elapsed clock for the rest of
    the turn and turn one edge blip into a duplicate card).
    """
    ref = self._card_ref
    if ref is None:
      self._ensure_card()
      ref = self._card_ref
      if ref is None:
        return
    if not force:
      now = time.monotonic()
      if now - self._last_progress_patch < turn_cards.CARDKIT_PROGRESS_MIN_INTERVAL:
        return
      self._last_progress_patch = now
    try:
      card = self._progress_card()
      if (
        cards.card_exceeds_rollover(
          card, turn_cards.TURN_CARD_ROLLOVER_BYTE_LIMIT)
        and len(self._steps) - self._active_start > 1
      ):
        self._roll_over(ref)
        return
      self._adopt(
        ref,
        self._await(self._ch.update_turn_card(ref, card, force=False)))
    except Exception as e:
      log.debug("fork: working card update failed: %s", e)

  def _roll_over(self, ref: CardRef) -> None:
    """Freeze the current part and continue the turn on a fresh branch card.

    A branch turn's working card appends one timeline element per event.
    Without rollover it kept growing for the whole turn until Lark rejected
    an append with 300315 ("element exceeds the limit"), degrading the
    entity — and the recovery card, built from the SAME oversized render,
    could not be created either, so every later update failed and the
    branch thread was left with a bare "card expired" note until Done
    (2026-12-22, oc_1869659d…). The main turn has rolled over at the same
    threshold since day one; the branch now rolls identically.
    """
    # The newest step moves to the new part (the main turn's rule), so the
    # new card is never born empty.
    new_start = len(self._steps) - 1
    frozen_card = cards.build_turn_card(
      "continued", steps=self._steps[self._active_start:new_start],
      elapsed=self._elapsed(), part_label=f"part {self._part}")
    # The frozen part is FINAL (never updated again), so it must never be
    # dropped: force=True.
    self._adopt(ref, self._await(
      self._ch.update_turn_card(ref, frozen_card, force=True)))
    self._active_start = new_start
    self._part += 1
    card = self._progress_card()
    try:
      sent, _ = self._await(
        self._ch.send_turn_card_in_thread(self._sess.root_msg_id, card))
    except Exception:
      # No live working card right now; the next progress event re-opens one
      # through ``_ensure_card`` with the steps from ``_active_start``.
      self._card_ref = None
      raise
    self._adopt(self._card_ref, sent)

  def _stream_preview(self) -> None:
    """Push the current preview onto the entity card."""
    ref = self._card_ref
    if ref is None:
      return
    try:
      self._await(self._ch.live_turn_answer(
        ref, self._preview, elapsed=self._elapsed()))
    except Exception as e:
      log.debug("fork: live answer update failed: %s", e)

  async def _elapsed_tick(self) -> bool:
    """Update the duration title and catch up the preview."""
    ref = self._card_ref
    if ref is None:
      return True  # the first progress event has not created the card yet
    return await self._ch.tick_entity_clock(
      ref,
      cards.turn_duration_title(self._elapsed(), has_tool_calls=self.has_tool_calls),
      preview=self._preview, answer_summary=self._live.summary)

  def start_clock(self) -> "asyncio.Task[None]":
    """Arm the elapsed ticker for this turn.

    Returns the task so the caller can stop it when the turn ends. The
    clock only patches addressable working elements.
    """
    self._clock = turn_cards.ElapsedClock()
    return asyncio.create_task(turn_cards.run_elapsed_clock(
      self._clock, self._elapsed_tick,
      turn_cards.CARDKIT_CLOCK_INTERVAL))

  async def render_stopping(self) -> None:
    """PATCH the working card to the 'stopping' state. Called from the main
    loop (ForkManager.interrupt), so awaits the channel directly."""
    if self._card_ref is None:
      return
    ref = self._card_ref
    try:
      self._adopt(ref, await self._ch.update_turn_card(
        ref, self._progress_card("stopping"), force=True))
    except Exception as e:
      log.debug("fork: stopping-card patch failed: %s", e)

  async def render_final(self, card: JsonObject) -> None:
    """Render a terminal card (stopped / error) through the turn-card API.

    Called from the main loop. A final card must never be dropped
    (``force=True``), and the channel may replace it, so the effective ref is
    adopted. With no card yet, the terminal card opens the branch's card.
    """
    try:
      ref = self._card_ref
      if ref is not None:
        self._adopt(ref, await self._ch.update_turn_card(
          ref, card, force=True))
        return
      sent, _ = await self._ch.send_turn_card_in_thread(
        self._sess.root_msg_id, card)
      self._adopt(None, sent)
    except Exception as e:
      log.warning("fork: failed to render terminal card: %s", e)

  def completed_answer(self) -> str:
    if self._steps and self._steps[-1].kind == "answer":
      return self._steps[-1].content
    return ""

  def on_event(self, ev: TurnEvent) -> None:
    if isinstance(ev, ProgressEvent):
      self._steps.append(cards.ThinkingStep(ev.kind, ev.summary))
      if ev.kind == "tool":
        self.has_tool_calls = True
        self._current_tool = ev.summary
        self._status_tool = ev.summary
      else:
        self._status_tool = ""
      if ev.first:
        self._ensure_card()
      if ev.kind in ("thinking", "reasoning"):
        # The preview follows the newest activity text (same rule as the main
        # turn): a reasoning block produces no answer deltas, so without
        # this the line froze on an old narration while Thinking kept
        # growing. The next answer delta overwrites it.
        preview = cards.thinking_preview(ev.summary)
        if preview:
          self._preview = preview
          self._stream_preview()
      self._update_working(force=ev.first)
    elif isinstance(ev, AnswerDeltaEvent):
      push = self._live.on_delta(
        ev.delta, reset=ev.reset, now=time.monotonic(),
        active=self._card_ref is not None)
      self._preview = self._live.text
      if push:
        self._stream_preview()
    elif isinstance(ev, AnswerEvent):
      self._steps.append(cards.ThinkingStep("answer", ev.text))
      # The completed message is authoritative; the earlier deltas were
      # pieces of it.
      self._live.on_answer(ev.text, now=time.monotonic())
      self._preview = self._live.text
      self._status_tool = ""
      self._stream_preview()
      self._update_working()
    elif isinstance(ev, DoneEvent):
      self._finish_clock()
      elapsed = self._elapsed()
      # Keep EVERY step in the Thinking panel — including answer steps — the
      # way the main turn does. Filtering answer steps out here made a
      # narration block (text before a tool call) vanish: it was neither the
      # body (only the LAST answer is) nor in the panel, so the branch
      # silently lost text the main chat would show.
      thinking = list(self._steps[self._active_start:])
      answers = [s.content for s in self._steps if s.kind == "answer"]
      final = answers[-1] if answers else ""
      if self._sess.interrupt_requested:
        # Interrupted mid-turn — show "stopped" (matches the main-turn stop
        # UX) rather than a "done" card for a turn the user cut short.
        card = self.stopped_card()
      else:
        segments = turn_cards.done_body_segments(self.steer_answers, final)
        parts = segments or [final]
        rendered = self._await(self._ch.deliver_reply_posts(
          self._sess.chat_id, parts, thread_anchor=self._sess.root_msg_id))
        if rendered != parts:
          replacements = dict(zip(parts, rendered))
          thinking = [replace(step, content=replacements.get(step.content, step.content))
                      if step.kind == "answer" else step for step in thinking]
        final = "\n\n".join(rendered)
        card = cards.build_turn_card(
          "done", body=final, body_segments=rendered if segments else None,
          steps=thinking, elapsed=elapsed, has_tool_calls=self.has_tool_calls,
          usage=ev.usage)
      try:
        ref = self._card_ref
        if ref is not None:
          # Put the complete answer on the entity card before the Done PUT
          # (the main turn does the same); a legacy card is a no-op.
          if final and not self._sess.interrupt_requested:
            self._await(self._ch.stream_turn_answer(
              ref, final, elapsed=self._elapsed()))
          self._adopt(ref, self._await(self._ch.update_turn_card(
            ref, card, force=True)))
        else:
          # Pure text answer, no tools → no working card was created.
          sent, _ = self._await(
            self._ch.send_turn_card_in_thread(
              self._sess.root_msg_id, card))
          self._adopt(None, sent)
      except Exception as e:
        # The card is the branch's only transport, so a failed Done write
        # must not swallow the answer. Post it as plain text INSIDE the
        # branch thread (CardRef.anchor / the root message), never at the
        # chat root where the main conversation lives.
        log.warning("fork: failed to render final card: %s", e)
        if final and not self._sess.interrupt_requested:
          try:
            self._await(self._ch.send_text_in_thread(
              self._sess.root_msg_id, final))
            log.warning("fork: answer sent as threaded text instead")
          except Exception as e2:
            log.error("fork: threaded text fallback failed too: %s", e2)
    elif isinstance(ev, ErrorEvent):
      self._steps.append(cards.ThinkingStep("reasoning", f"⚠️ {ev.message}"))
      self._update_working()

  def _finish_clock(self, task: asyncio.Task[None] | None = None) -> None:
    if self._clock is not None:
      self._clock.finish(task)


class ForkManager:
  """Owns all live forks for one chat and routes turns to them."""

  def __init__(
    self,
    channel: Channel,
    chat_id: str,
    notify: Callable[[str], Awaitable[None]],
    *,
    max_forks: int = _MAX_FORKS,
    fork_root: str = "",
    project_dir: str = "",
    arm_watch: "WatchArmer | None" = None,
    stop_watches: "Callable[[str], Awaitable[int]] | None" = None,
  ):
    self._ch = channel
    self._chat_id = chat_id
    self._notify = notify  # async: post a status line to the MAIN chat
    self._max = max_forks
    self._fork_root = fork_root or _default_fork_root(chat_id)
    # This chat's project — scanned for fork branches git still holds but the
    # registry never recorded (branches made before the registry existed).
    self._project_dir = project_dir
    self._loop = asyncio.get_running_loop()
    self._forks: dict[str, ForkSession] = {}  # thread_id -> session
    self._tasks: set[asyncio.Task[None]] = set()
    # Host-supplied watch hooks (see WatchArmer / stop_watches). Without an
    # armer a fork never gets one installed and its Monitor calls stay
    # denied; with it, a DEFAULT branch can arm daemon-owned watches scoped to
    # its own thread + worktree.
    self._arm_watch = arm_watch
    self._stop_watches = stop_watches
    # close-card message id -> its note, so a click on that card's Merge /
    # Discard button can PATCH it into a frozen result instead of leaving a
    # live button behind. Memory-only: an old card whose note is gone still
    # works, it just gets a result card posted under it instead.
    self._close_notes: dict[str, str] = {}
    # Close and decision clicks share the worktree and may arrive together.
    self._close_lock = asyncio.Lock()
    # Reclaim worktrees a previous daemon process left behind. Once per
    # process, so a re-entered main loop never reaps a live fork.
    try:
      fork_workspace.sweep(self._fork_root)
    except Exception as e:
      # This runs inside __init__, i.e. daemon startup. An unreclaimable
      # leftover must degrade to a warning, never take the bot down before it
      # has answered a single message.
      log.warning("fork: sweeping old workspaces failed: %s", e)

  def get(self, thread_id: str) -> ForkSession | None:
    return self._forks.get(thread_id) if thread_id else None

  def _live_sessions(self) -> list["ForkSession"]:
    """Sessions that still own a running agent.

    A fork whose close was accepted (`closing`) has no model process left: it
    is waiting on its Merge/Discard card, which is stateless and survives a
    restart (the startup sweep commits and reclaims its worktree, and the
    branch outlives it). Counting it as "live" made `/restart`, `/exit`,
    `/dissolve` and `/upgrade` refuse FOREVER after a `/fork close` — the
    refusal points at `/fork close`, which only re-posts the card — and
    charged the pending decision against `MAX_FORKS`.
    """
    return [s for s in self._forks.values() if not s.closing]

  def count(self) -> int:
    """Number of branches that still hold a model process (see `_live_sessions`)."""
    return len(self._live_sessions())

  def listing(self) -> list[ForkInfo]:
    """Every branch this chat has — LIVE and closing, oldest first.

    Closing branches are included on purpose, which is exactly what
    ``_live_sessions`` / ``count`` / ``branch_labels`` exclude: their agent is
    stopped, so the daemon-ending guards must not see them, yet they still
    hold a worktree on disk waiting for a Merge/Discard click. That is the one
    state with no other entry point — nothing else in the chat lists it.

    Order is registration order (a dict preserves insertion, and ``close``
    pops), i.e. oldest first. Sorting on ``fork_id`` would be equivalent but
    would put a timestamp ahead of a branch opened by an older build.
    """
    out: list[ForkInfo] = [
      _info_from_session(sess) for sess in self._forks.values()]
    live_branches = {info.branch for info in out if info.branch}
    for info in self._dormant_infos(skip=live_branches):
      out.append(info)
    return out

  def _record_branch(self, sess: ForkSession) -> None:
    """Persist a writable branch under the fork root (idempotent per branch)."""
    info = _info_from_session(sess)
    if not info.writable or not info.branch:
      return
    rows = [r for r in _load_registry(self._fork_root)
            if _row_str(r, "branch") != info.branch]
    rows.append(_registry_row(info))
    _save_registry(self._fork_root, rows)

  def _forget_branch(self, branch: str) -> None:
    """Drop a branch's persisted row once it is merged or deleted."""
    if not branch:
      return
    rows = _load_registry(self._fork_root)
    kept = [r for r in rows if _row_str(r, "branch") != branch]
    if len(kept) != len(rows):
      _save_registry(self._fork_root, kept)

  def _dormant_infos(self, skip: set[str] | None = None) -> list[ForkInfo]:
    """Persisted branches whose branch still holds unmerged work.

    Every row is validated against git: a branch deleted or merged by hand is
    pruned from the registry, so a stale row never shows up (or offers a merge
    that can only fail). ``skip`` is the set of branches a live session owns in
    this process — those are already listed from memory and must not pay (or
    risk) a git check against their own appends.
    """
    skip = skip or set()
    rows = _load_registry(self._fork_root)
    out: list[ForkInfo] = []
    keep: list[JsonObject] = []
    for row in rows:
      info = _info_from_row(row)
      if info is None:
        log.warning("fork registry: dropping malformed row %s", row)
        continue
      if info.branch in skip:
        keep.append(row)
        continue
      if not fork_workspace.branch_exists(info.project, info.branch):
        log.info("fork registry: pruning %s — branch no longer exists",
                 info.branch)
        continue
      if fork_workspace.branch_merged(info.project, info.branch):
        log.info("fork registry: pruning %s — already merged", info.branch)
        continue
      keep.append(row)
      out.append(info)
    if len(keep) != len(rows):
      _save_registry(self._fork_root, keep)
    # Adopt the branches git still holds that the registry never saw — a
    # branch opened by a build before this registry existed would otherwise
    # stay invisible forever, which is the very bug this listing fixes.
    project = self._project_dir
    if project:
      known = {_row_str(row, "branch") for row in keep} | skip
      for branch in fork_workspace.list_fork_branches(project):
        if branch in known:
          continue
        if fork_workspace.branch_merged(project, branch):
          log.info("fork listing: ignoring merged branch %s", branch)
          continue
        out.append(ForkInfo(
          fork_id=branch[len(fork_workspace.FORK_BRANCH_PREFIX):],
          thread_id="", root_msg_id="", anchor_msg_id="",
          chat_id=self._chat_id, branch=branch, worktree="", project=project,
          base="", writable=True, isolated=False, closing=False, prompt0="",
          dormant=True))
    return out

  def dormant_branch(self, thread_id: str) -> ForkInfo | None:
    """A persisted branch whose thread has no live session in this process."""
    if not thread_id:
      return None
    for info in self._dormant_infos():
      if info.thread_id == thread_id:
        return info
    return None

  async def notice_dormant(self, info: ForkInfo) -> None:
    """Answer a message in a persisted branch's thread.

    The thread's Lark history is still readable, but its model process died
    with the daemon that ran it — falling through to the MAIN chat would
    answer it out of context. Say what happened and how to land the work.
    """
    text = (
      "🍴 This branch's session ended when the daemon restarted; its work is "
      f"committed on `{info.branch}`.\n\n"
      f"Merge by hand in `{_short_path(info.project)}`: "
      f"`git merge --no-ff {info.branch}` · drop it: "
      f"`git branch -D {info.branch}`. `/forks` lists it until then; "
      "`/fork <prompt>` in the main chat starts a new branch.")
    try:
      await self._ch.send_card_in_thread(
        info.root_msg_id,
        cards.build_markdown_card(text, title="🍴 Branch", color="grey"))
    except Exception as e:
      log.warning("fork: dormant notice failed: %s", e)

  def branch_labels(self) -> list[str]:
    """Human-facing label per live branch, for guard / refusal messages.

    A writable branch is named by its git branch (what the user can review and
    merge); a `/consult` branch has no branch, so it is labelled by its kind.
    Closing branches are excluded: their agent is already stopped, so a
    daemon-ending command has nothing of theirs to tear down.
    """
    labels: list[str] = []
    for sess in self._live_sessions():
      labels.append(
        sess.workspace.branch if sess.workspace is not None
        else "a /consult branch")
    return labels

  async def open(
    self,
    *,
    main_agent: CodingAgent,
    anchor_msg_id: str,
    parent_sid: str,
    project_dir: str,
    model: str,
    prompt: str,
    writable: bool = True,
    fresh: bool = False,
    isolated: bool,
  ) -> None:
    """Open a branch: validate, create its workspace, open the Lark sub-thread,
    register it, and run the first turn. Self-contained — posts its own
    decline/status messages so the caller can fire-and-forget.

    ``writable`` distinguishes the two commands: `/fork` builds an isolated git
    worktree (and is REFUSED when the project is not a git repo — there is no
    branch to review or merge back from), while `/consult` is the old
    read-only branch. ``fresh`` drops the parent transcript: the branch still
    gets the project snapshot (its worktree) but starts a brand-new session,
    so a huge or noisy main conversation does not follow it in. ``isolated``
    (`/fork --isolated`) re-enables the OS sandbox + edit guard; otherwise
    the branch inherits the parent session's settings and can do whatever the
    main chat can, working in its own checkout.

    ``isolated`` has NO default on purpose: it decides whether the branch is
    confined, so a caller must STATE the mode it wants. A default here would
    be a silently privilege-bearing choice for whichever caller forgot it.
    """
    name = "/fork" if writable else "/consult"
    if not main_agent.supports_fork():
      await self._notify(
        f"`{name}` isn't supported by the current agent. It needs Claude or "
        "Codex (session forking + a read-only sandbox) — switch with "
        "`/agent claude` or `/agent codex`.")
      return
    if not self._ch.supports_threads():
      await self._notify(
        f"`{name}` needs a group chat that supports sub-threads — this chat "
        "doesn't.")
      return
    if self.count() >= self._max:
      await self._notify(
        f"Too many open branches (max {self._max}). Close one with "
        f"`{name} close` inside its thread.")
      return
    # Same anchor ⇒ same Lark thread ⇒ the branch that already owns it. Refuse
    # BEFORE the snapshot/agent fork: the root card is the only way to learn
    # the thread id, so this is the one point where the collision is knowable
    # for free.
    busy = self._existing_session("", anchor_msg_id)
    if busy is not None:
      log.info("fork: refused — anchor %s already serves thread %s",
               anchor_msg_id, busy.thread_id)
      await self._notify(self._thread_busy_text(busy))
      return
    if writable and not isolated:
      # A DEFAULT branch inherits the session's permissions. A session that
      # gates tools on user approval cannot honour that — a fork turn cannot
      # pop an approval card — so the branch is REFUSED, never silently run
      # unapproved (more privilege than the chat it came from). The refusal
      # names `--isolated`, which needs no approval.
      refusal = main_agent.full_access_refusal()
      if refusal:
        log.info("fork: default branch refused: %s", refusal)
        await self._notify(refusal)
        return

    fork_agent: CodingAgent | None = None
    workspace: fork_workspace.ForkWorkspace | None = None
    fork_id = _new_fork_id()
    # ONE expression of the branch's confinement. The adapters read
    # `spec.full_access`, so that flag (below) and the mode we log/report are
    # both derived from THIS value — two independent derivations could drift,
    # and the e2e greps the logged mode to decide what actually ran.
    mode = "read-only" if not writable else (
      "isolated" if isolated else "inherit")
    if writable:
      try:
        workspace = await asyncio.to_thread(
          fork_workspace.create, project_dir, self._fork_root, fork_id)
      except Exception as e:
        # Refused, not degraded: a writable branch with no branch to hold its
        # work is a trap. /consult is the read-only alternative. This runs in
        # a fire-and-forget task, so an unexpected exception (a git timeout,
        # a permission change) must become a card here — it would otherwise
        # escape silently and leave a worktree plus no reply.
        log.warning("fork: workspace creation refused: %s", e)
        await self._notify(
          f"⚠️ `/fork` needs a git repository here: {e}\n\n"
          "Nothing was started. Use `/consult <prompt>` for a read-only "
          "branch, or move the project into a git repo.")
        return
    try:
      spec: ForkWorkspaceSpec | None = workspace.spec() if workspace else None
      if spec is not None:
        # A `/fork` branch INHERITS the parent session's settings by default;
        # `--isolated` is the opt-in to the OS sandbox + edit guard.
        spec = replace(spec, full_access=(mode == "inherit"))
      fork_agent = await main_agent.fork(
        # A fresh branch passes no parent session: Claude starts a new
        # transcript (fork_session stays off) and Codex a new thread.
        "" if fresh else parent_sid, project_dir, model, workspace=spec)
      if fork_agent is None:
        if workspace is not None:
          await asyncio.to_thread(workspace.cleanup)
        await self._notify(f"`{name}` is unsupported by the current agent.")
        return
      root_card = cards.build_markdown_card(
        self._root_card_text(workspace, prompt, fresh=fresh,
                             isolated=(mode == "isolated"),
                             project=project_dir),
        title="🍴 Fork" if writable else "🔎 Consult", color="indigo")
      root_id, thread_id = await self._ch.send_card_in_thread(
        anchor_msg_id, root_card)
    except Exception as e:
      log.warning("fork: open failed: %s", e)
      if fork_agent is not None:
        await fork_agent.stop()
      if workspace is not None:
        await asyncio.to_thread(workspace.cleanup)
      await self._notify(f"⚠️ Couldn't open the fork: {e}")
      return

    if not thread_id:
      # No thread id back → can't route follow-ups; don't leak the subprocess
      # or the snapshot.
      await fork_agent.stop()
      if workspace is not None:
        await asyncio.to_thread(workspace.cleanup)
      await self._notify(
        "⚠️ Lark didn't return a thread id; fork not started.")
      return

    busy = self._existing_session(thread_id, anchor_msg_id)
    if busy is not None:
      # The authoritative check: Lark can hand back a thread that already has
      # a branch even for a fresh anchor (a topic chat routes every message
      # under one thread id). Registering here would REPLACE that session —
      # orphaning its agent, and a deferred close's branch with its pending
      # Merge/Discard card. Release what this attempt built and say so.
      log.warning("fork: thread %s already has a branch; refusing a second",
                  thread_id)
      await fork_agent.stop()
      if workspace is not None:
        await asyncio.to_thread(workspace.cleanup)
      await self.notice(thread_id, self._thread_busy_text(busy))
      return

    # Hand the thread anchor to the fork agent BEFORE its first turn runs, so
    # any `nemo-send image/file` the agent issues replies into this sub-thread
    # instead of the main chat.
    await fork_agent.bind_reply_anchor(root_id)

    sess = ForkSession(
      agent=fork_agent, root_msg_id=root_id, thread_id=thread_id,
      chat_id=self._chat_id, prompt0=prompt, anchor_msg_id=anchor_msg_id,
      fork_id=fork_id,
      workspace=workspace, writable=writable, isolated=(mode == "isolated"),
      project_dir=project_dir, model=model)
    self._forks[thread_id] = sess
    # Persist the branch immediately: the commit lives in git, and a restart
    # before `/fork close` must still find the branch through `/forks`.
    if writable and workspace is not None and workspace.branch:
      try:
        await asyncio.to_thread(self._record_branch, sess)
      except Exception as e:
        # Never lose the live branch over bookkeeping; /forks still lists it
        # from memory, and close/merge try to forget it later.
        log.warning("fork: could not record branch %s: %s",
                    workspace.branch, e)
    # Full ids (not truncated): correlating the Lark-assigned thread_id across
    # the open → follow-up → close round-trip needs the exact value.
    log.info("fork opened: thread=%s root=%s workspace=%s branch=%s mode=%s",
             thread_id, root_id, workspace.path if workspace else "",
             workspace.branch if workspace else "", mode)
    if self._should_arm_watches(mode):
      # A DEFAULT branch inherits the main chat's privileges, so it gets the
      # same daemon-owned watch channel — scoped to THIS branch: the host's
      # armer tags the watch with this thread (cards land in this thread) and
      # this worktree (spawn cwd), and close() stops them with the branch.
      # An isolated / read-only branch never reaches here (its Monitor hook
      # keeps the plain denial).
      host_arm = self._arm_watch
      assert host_arm is not None  # _should_arm_watches checked it

      async def _arm_for_this_branch(
        tool_input: dict[str, object],
      ) -> tuple[bool, str]:
        return await host_arm(sess, tool_input)

      fork_agent.set_watch_armer(_arm_for_this_branch, self._loop)
    self._spawn_turn(sess, prompt)

  def _should_arm_watches(self, mode: str) -> bool:
    """True when this branch gets the fork-scoped daemon watch armer.

    ONLY a default (``inherit`` / full-access) branch does: an ``--isolated``
    or read-only branch runs sandboxed, and a daemon-owned watch spawns on
    the HOST outside that sandbox, so allowing one would be a sandbox escape.
    Needs a host-supplied armer to install in the first place (tests and
    embedders may pass none).
    """
    return mode == "inherit" and self._arm_watch is not None

  @staticmethod
  def _root_card_text(
    workspace: "fork_workspace.ForkWorkspace | None", prompt: str,
    fresh: bool = False, isolated: bool = False, project: str = "",
  ) -> str:
    base = ""
    if workspace is None:
      opening = "Read-only branch — tools, no file edits."
      close = "`/consult close`"
      origin_proj = project
    elif not isolated:
      opening = (
        f"Writable branch `{workspace.branch}` — own worktree, inherits this "
        "chat's permissions; main workspace is **read-only by instruction**.")
      close = "`/fork close`"
      origin_proj, base = workspace.project, workspace.base
    else:
      opening = (
        f"Writable branch `{workspace.branch}` — isolated checkout, "
        "OS-sandboxed; main workspace never written.")
      close = "`/fork close`"
      origin_proj, base = workspace.project, workspace.base
    context = (
      "Clean context — this branch does NOT see the main conversation."
      if fresh else "Shares this chat's context.")
    meta: list[str] = []
    if origin_proj:
      origin = f"From `{_short_path(origin_proj)}`"
      if base:
        origin += f" @ {base[:7]}"
      meta.append(origin)
    meta.append(f"Reply here to continue · {close} to end.")
    return (
      f"{context}\n\n{opening}\n\n" + " · ".join(meta)
      + f"\n\n> {prompt[:300]}")

  async def notice(self, thread_id: str, text: str) -> None:
    """Post a short line into a branch's thread (command refusals, help).

    Branches own their thread: a refusal MUST land there, not in the main
    chat, or the user sees an answer with no question next to it."""
    sess = self._forks.get(thread_id)
    if sess is None:
      return
    title = "🍴 Branch" if sess.writable else "🔎 Consult"
    try:
      await self._ch.send_card_in_thread(
        sess.root_msg_id,
        cards.build_markdown_card(text, title=title, color="grey"))
    except Exception as e:
      log.warning("fork: notice failed: %s", e)

  def route(
    self, thread_id: str, prompt: str, message_id: str = "", *, steer: bool = True,
    prompt_summary: str | None = None,
  ) -> bool:
    """Route a follow-up message (already known to be in this fork's thread)
    to a new fork turn. Returns False if the thread is not a live fork.

    ``message_id`` is the user's message in the thread, so the branch can put
    the same THINKING / OneSecond reactions on it the main chat does.

    A CLOSED fork is still a known thread (its worktree waits on the Merge /
    Discard card), but its model process is gone — answering here would run a
    turn on a stopped agent. Say why instead, so the message is not silently
    swallowed or misfiled into the main conversation."""
    sess = self._forks.get(thread_id)
    if sess is None:
      return False
    if sess.closing:
      log.info("fork route refused: fork is closing (thread=%s)", thread_id)
      self._spawn_notice(
        thread_id,
        "🍴 This fork is waiting on the Merge / Discard card above. "
        "Use its buttons, or send `/fork close` again to refresh the card.")
      return True
    if sess.close_requested:
      self._spawn_notice(thread_id, "🍴 This fork is closing.")
      return True
    log.info("fork route: thread=%s", thread_id)
    # A real user message resets the watch wake-up budget (mirrors the main
    # chat's IdleTurnBudget reset on any genuine message).
    sess.watch_wake_turns = 0
    self._spawn_turn(sess, prompt, message_id=message_id, steer=steer,
                     prompt_summary=prompt_summary)
    return True

  def wake_for_watch(self, watch: Watch) -> None:
    """Wake a branch's model once when a watch owned by that branch ended.

    The fork counterpart of the main loop re-queueing ``_watch_done_message``:
    the branch's watch has streamed every report to its card in the branch's
    thread already, so this only gives the branch model the chance to react.
    Runs on the main loop (called from ``WatchManager.on_finished``).
    A closing/vanished branch is not woken — its agent is already stopped —
    and repeated wake-ups are capped like the main chat's idle turns.
    """
    if watch.status == "stopped":
      # Stopped by close()/shutdown()/stop-file: the stop already knows, and
      # a branch being torn down must not be woken into a new turn.
      log.info("fork watch %s was stopped (thread=%s) — no wake-up turn",
               watch.watch_id, watch.thread_id)
      return
    sess = self._forks.get(watch.thread_id)
    if sess is None or sess.closing or sess.close_requested:
      log.info(
        "fork watch %s ended for a closed or unknown branch (thread=%s) — "
        "no wake-up turn", watch.watch_id, watch.thread_id)
      return
    if sess.watch_wake_turns >= MAX_WATCH_WAKE_TURNS:
      log.info(
        "fork watch wake-up budget spent (%d) thread=%s watch=%s",
        MAX_WATCH_WAKE_TURNS, sess.thread_id, watch.watch_id)
      self._spawn_notice(
        sess.thread_id,
        f"👀 后台监控「{watch.description}」已结束，但自动唤醒已达上限"
        f"（连续 {MAX_WATCH_WAKE_TURNS} 次），不再自动开新一轮。"
        "回复任意消息即可继续。")
      return
    sess.watch_wake_turns += 1
    log.info("fork watch wake-up turn: thread=%s watch=%s (%d/%d)",
             sess.thread_id, watch.watch_id, sess.watch_wake_turns,
             MAX_WATCH_WAKE_TURNS)
    self._spawn_turn(sess, watch_done_prompt(watch), watch_wake=True)

  def _spawn_notice(self, thread_id: str, text: str) -> None:
    """Post a notice from a SYNC caller (route runs outside the fork's loop
    coroutine) without blocking the message pump."""
    t = asyncio.create_task(self.notice(thread_id, text))
    self._tasks.add(t)
    t.add_done_callback(self._tasks.discard)

  def active_turn(self, thread_id: str) -> int:
    """Seq of the turn currently running in this fork (0 = none)."""
    sess = self._forks.get(thread_id)
    return sess.active_seq if sess is not None else 0

  async def interrupt(self, thread_id: str,
                      expect_seq: int | None = None) -> bool:
    """Interrupt this fork's in-flight turn (the fork-scoped Stop button).
    PATCHes its card to 'stopping' and interrupts ONLY this fork's agent —
    the main turn and other forks are untouched. No-op if the thread isn't a
    live fork or has no turn running.

    ``expect_seq`` pins the interrupt to one specific turn (see
    ``active_turn``): if that turn has already ended and a NEW one started,
    the interrupt is dropped instead of aborting the follow-up the user just
    sent. Checked immediately before the call, with no await in between."""
    sess = self._forks.get(thread_id)
    if sess is None:
      return False
    seq = sess.active_seq if expect_seq is None else expect_seq
    if not seq or sess.active_seq != seq:
      return False
    log.info("fork interrupt: thread=%s seq=%d", thread_id, seq)
    sess.interrupt_requested = True
    if sess.steering is not None:
      sess.steering.accepting = False
    if sess.renderer is not None:
      await sess.renderer.render_stopping()
    if sess.active_seq != seq:
      return False
    try:
      await sess.agent.interrupt()
    except Exception as e:
      log.warning("fork interrupt failed: %s", e)
    return True

  async def clear(self, thread_id: str) -> bool:
    """Forget this branch's conversation, keeping its workspace and branch.

    `/clear` in the main chat drops the MAIN SDK session. In a branch the
    only sensible meaning is "reset THIS branch", so it reconnects that
    branch's own agent with no session id: a blank transcript, the same
    worktree, the same branch (files on disk are independent of the
    transcript). Turns are serialized by ``sess.lock``, so a clear typed
    while a turn runs waits for it to finish — the main chat defers
    `/clear` the same way — instead of ripping the client out from under an
    in-flight answer.
    """
    sess = self._forks.get(thread_id)
    if sess is None:
      return False
    if sess.closing or sess.close_requested:
      # The model process is gone; there is no conversation left to clear.
      await self.notice(
        thread_id,
        "🍴 This fork is waiting for a decision on its Merge / Discard card.")
      return False
    sess.pending_clears += 1
    try:
      if sess.steering is not None:
        sess.steering.accepting = False
      if sess.lock.locked():
        # Say it landed after the turn, so it doesn't look ignored for minutes.
        self._spawn_notice(
          thread_id,
          "🧹 Clearing this branch's context once the current turn finishes…")
      async with sess.lock:
        # Close may have been requested while the reset was waiting for the
        # lock. Let that request finish without reopening the branch.
        if self._forks.get(thread_id) is not sess or sess.closing or sess.close_requested:
          return False
        try:
          await sess.agent.reset(sess.project_dir, sess.model, resume="")
        except Exception as e:
          log.warning("fork clear failed: thread=%s: %s", thread_id, e)
          await self.notice(thread_id, f"⚠️ Could not clear this branch: {e}")
          return False
        sess.watch_wake_turns = 0
    finally:
      sess.pending_clears -= 1
    log.info("fork cleared: thread=%s", thread_id)
    await self.notice(
      thread_id,
      "🧹 Branch context cleared — same workspace and branch, fresh "
      "conversation. The main chat is untouched.")
    return True

  def _spawn_turn(
    self, sess: ForkSession, prompt: str, message_id: str = "", *,
    steer: bool = False, watch_wake: bool = False, prompt_summary: str | None = None,
  ) -> None:
    if prompt_summary is None:
      prompt_summary = "" if watch_wake else cards.turn_summary(prompt)
    followup = _ForkInput(prompt, message_id, prompt_summary=prompt_summary, watch_wake=watch_wake)
    steering = sess.steering
    if steer and steering is not None and steering.accepting and not sess.interrupt_requested:
      steering.followups.append(followup)

    # Queue every input on the turn lock in arrival order. A successfully
    # delivered steer skips its queued turn after the active turn settles.
    if message_id and sess.lock.locked():
      ack_task = asyncio.create_task(self._move_pending_ack(sess, message_id))
      self._tasks.add(ack_task)
      ack_task.add_done_callback(self._tasks.discard)
    if steering is not None and steer:
      self._schedule_fork_steers(sess, steering)
    task = asyncio.create_task(self._run_turn(sess, followup))
    self._tasks.add(task)
    task.add_done_callback(self._tasks.discard)

  def _schedule_fork_steers(self, sess: ForkSession, steering: _ForkSteering) -> None:
    if (steering.accepting and steering.saw_tool and steering.task is None
        and steering.attempted < len(steering.followups)):
      steering.task = asyncio.create_task(self._deliver_fork_steers(sess, steering))

  def _fork_tool_boundary(self, sess: ForkSession, steering: _ForkSteering) -> None:
    if sess.steering is steering:
      steering.saw_tool = True
      self._schedule_fork_steers(sess, steering)

  async def _deliver_fork_steers(self, sess: ForkSession, steering: _ForkSteering) -> None:
    try:
      while steering.attempted < len(steering.followups):
        if (sess.active_seq != steering.seq or not steering.accepting
            or sess.interrupt_requested or sess.close_requested or sess.closing):
          break
        followup = steering.followups[steering.attempted]
        steering.attempted += 1
        renderer = sess.renderer
        if renderer is not None:
          followup.previous_answer = renderer.completed_answer()
        try:
          receipt = await sess.agent.submit_steer(followup.prompt, followup.message_id)
        except Exception as exc:
          log.warning("Steer failed in branch %s: %s", sess.thread_id, exc)
          continue
        followup.receipt = receipt
        if receipt is None or receipt.disposition == "unconsumed":
          # A refused input stays first in the queue. Later messages must
          # wait behind it instead of overtaking it through another steer.
          steering.accepting = False
          break
        if receipt.accepted:
          log.info("Steered message into fork: thread=%s seq=%d id=%s",
                   sess.thread_id, steering.seq, followup.message_id)
          await self._ack_fork_steer(sess, followup)
    finally:
      steering.task = None

  async def _ack_fork_steer(self, sess: ForkSession, followup: _ForkInput) -> None:
    if not followup.message_id:
      return
    await self._clear_pending_ack(sess, followup.message_id)
    try:
      followup.get_id = await self._ch.add_reaction(followup.message_id, "Get")
    except Exception as exc:
      log.warning("Could not acknowledge branch steer %s: %s", followup.message_id, exc)

  async def _settle_fork_steers(
    self, sess: ForkSession, steering: _ForkSteering, renderer: _ForkRenderer,
  ) -> None:
    steering.accepting = False
    if steering.task is not None:
      await steering.task
    accepted = [(entry, entry.receipt) for entry in steering.followups if entry.receipt is not None]
    if accepted:
      try:
        await asyncio.to_thread(
          sess.agent.settle_steers, [(entry.prompt, receipt) for entry, receipt in accepted],
        )
      except Exception as exc:
        log.warning("Could not reconcile branch steers (%s): %s", sess.thread_id, exc)
    for entry, receipt in accepted:
      if receipt.disposition in ("consumed", "pending"):
        entry.run_as_turn = False
        if receipt.disposition == "consumed" and not entry.get_id:
          await self._ack_fork_steer(sess, entry)
        if entry.previous_answer and not receipt.client_id:
          renderer.steer_answers.append(entry.previous_answer)
        continue
      if entry.get_id:
        try:
          await self._ch.remove_reaction(entry.message_id, entry.get_id)
        except Exception as exc:
          log.warning("Could not revert branch steer reaction %s: %s", entry.message_id, exc)
      if receipt.notice:
        await self.notice(sess.thread_id, receipt.notice)
      if receipt.disposition == "unknown":
        entry.run_as_turn = False
        await self.notice(sess.thread_id, unknown_steer_message(receipt.client_id))
      elif sess.interrupt_requested or sess.closing or sess.close_requested:
        entry.run_as_turn = False

  async def _move_pending_ack(self, sess: ForkSession,
                              message_id: str) -> None:
    """Move the OneSecond pending ack to the latest queued message.

    Mirrors the main chat's ``_ack_pending``: a message that arrived while a
    turn was running is waiting in the fork's lock queue, so it gets the same
    "wait a second" reaction — only the newest queued message carries it.
    """
    async with sess.ack_lock:
      prev_id, prev_rid = sess.pending_ack_msg_id, sess.pending_ack_reaction_id
      sess.pending_ack_msg_id = ""
      sess.pending_ack_reaction_id = ""
      if prev_id and prev_rid and prev_id != message_id:
        try:
          await self._ch.remove_reaction(prev_id, prev_rid)
        except Exception as e:
          log.warning("fork: failed to move pending ack: %s", e)
      if not message_id:
        return
      try:
        rid = await self._ch.add_reaction(message_id, "OneSecond")
      except Exception as e:
        log.warning("fork: failed to add pending ack: %s", e)
        return
      sess.pending_ack_msg_id = message_id
      sess.pending_ack_reaction_id = rid

  async def _clear_pending_ack(self, sess: ForkSession, message_id: str = "") -> None:
    """Remove the matching queued message's reaction (or the latest on close)."""
    async with sess.ack_lock:
      msg_id, rid = sess.pending_ack_msg_id, sess.pending_ack_reaction_id
      if message_id and msg_id != message_id:
        return
      sess.pending_ack_msg_id = ""
      sess.pending_ack_reaction_id = ""
      if msg_id and rid:
        try:
          await self._ch.remove_reaction(msg_id, rid)
        except Exception as exc:
          log.debug("fork: failed to clear pending ack: %s", exc)

  async def _run_turn(self, sess: ForkSession, followup: _ForkInput) -> None:
    ack_msg_id = followup.message_id
    ack_reaction_id = ""

    async def _clear_ack() -> None:
      nonlocal ack_reaction_id
      if ack_reaction_id and ack_msg_id:
        rid = ack_reaction_id
        ack_reaction_id = ""
        try:
          await self._ch.remove_reaction(ack_msg_id, rid)
        except Exception as e:
          log.debug("fork: failed to clear THINKING reaction: %s", e)

    # Per-fork lock serializes turns *within* one fork (single SDK client);
    # different forks + the main turn still run concurrently.
    async with sess.lock:
      # This turn is starting: the wait is over — swap OneSecond for
      # THINKING, the same reaction the main chat shows for an in-flight
      # message.
      if not followup.run_as_turn or sess.closing or sess.close_requested:
        if ack_msg_id:
          await self._clear_pending_ack(sess, ack_msg_id)
        return
      sess.turn_seq += 1
      seq = sess.turn_seq
      sess.active_seq = seq
      log.info("fork turn start: thread=%s", sess.thread_id)
      sess.interrupt_requested = False
      renderer = _ForkRenderer(
        self._ch, sess, self._loop, clear_ack=_clear_ack,
        prompt_summary=followup.prompt_summary)
      sess.renderer = renderer
      # Same cadence as the main turn: the timeline title is repainted
      # on a fixed clock, not only when an event happens to arrive.
      clock_task = renderer.start_clock()
      steering = (
        _ForkSteering(seq) if sess.writable and not sess.pending_clears
        and not followup.watch_wake and sess.agent.supports_steering() else None
      )
      sess.steering = steering
      done: DoneEvent | None = None

      def _on_event(event: TurnEvent) -> None:
        nonlocal done
        if isinstance(event, DoneEvent):
          done = event
          return
        if isinstance(event, ProgressEvent) and event.kind == "tool" and steering is not None:
          self._loop.call_soon_threadsafe(self._fork_tool_boundary, sess, steering)
        renderer.on_event(event)

      try:
        try:
          if ack_msg_id:
            await self._clear_pending_ack(sess, ack_msg_id)
            try:
              ack_reaction_id = await self._ch.add_reaction(ack_msg_id, "THINKING")
            except Exception as exc:
              log.warning("fork: failed to add THINKING reaction: %s", exc)
          if sess.interrupt_requested or sess.closing or sess.close_requested:
            await renderer.render_final(renderer.stopped_card())
            return
          await sess.agent.run_turn(followup.prompt, _on_event)
        finally:
          if steering is not None:
            await self._settle_fork_steers(sess, steering, renderer)
        if done is not None:
          await asyncio.to_thread(renderer.on_event, done)
      except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
          raise
        log.info("Fork turn cancelled by its agent: %s", sess.thread_id)
        await renderer.render_final(renderer.stopped_card())
      except Exception as e:
        if sess.interrupt_requested:
          # Interrupt can surface as an exception (e.g. the agent aborts its
          # turn) rather than a DoneEvent — render "stopped", not "error".
          log.info("fork turn interrupted: thread=%s", sess.thread_id)
          try:
            await renderer.render_final(renderer.stopped_card())
          except Exception as e2:
            log.debug("fork: stopped-card render failed: %s", e2)
        else:
          log.warning("fork turn failed: %s", e)
          card = cards.build_turn_card(
            "error", body=f"⚠️ fork turn failed: {e}",
            elapsed=int(time.time() - renderer.start), has_tool_calls=renderer.has_tool_calls)
          try:
            await renderer.render_final(card)
          except Exception as e2:
            log.warning("fork: failed to render error card: %s", e2)
      finally:
        await _clear_ack()
        renderer._finish_clock(clock_task)
        sess.renderer = None
        sess.steering = None
        if sess.active_seq == seq:
          sess.active_seq = 0

  def _existing_session(
    self, thread_id: str, anchor_msg_id: str,
  ) -> "ForkSession | None":
    """The branch a new `/fork` here would collide with, if any.

    A branch IS a Lark thread: `thread_id` is the routing key, so two sessions
    under one id cannot coexist — the second registration replaces the first
    and silently orphans its agent (and, after a deferred close, the branch
    waiting on its Merge/Discard card). Two keys can identify that thread: the
    id Lark returns for the root card (authoritative, but only known AFTER
    sending it) and the message the card replies to (known BEFORE anything is
    created). A repeated `/fork` on the same anchor always lands in that
    anchor's thread, so the anchor check refuses the common case without
    building a snapshot or spawning an agent.
    """
    if thread_id:
      sess = self._forks.get(thread_id)
      if sess is not None:
        return sess
    if anchor_msg_id:
      for s in self._forks.values():
        if s.anchor_msg_id == anchor_msg_id:
          return s
    return None

  @staticmethod
  def _thread_busy_text(existing: "ForkSession") -> str:
    if existing.closing:
      return (
        "This thread's branch is waiting on its Merge / Discard "
        "card — answer that card (or send `/fork close` again to re-post "
        "it) before opening another branch here.")
    return (
      "This thread already has a branch, and every message here is routed to "
      "it — a second branch would replace the first. Close it with "
      "`/fork close` inside the thread first.")

  def _session_for_branch(
    self, project: str, branch: str,
  ) -> "ForkSession | None":
    """The CLOSED session in this process that owns `project`/`branch`.

    Matched on project AND branch AND `closing`: a decision click only ever
    reclaims a fork whose close was accepted, and the click token is
    attacker-supplied input (it is posted on a card anyone in the chat can
    act on). Matching on the branch name alone let a crafted `fork_drop`
    reach a LIVE fork — its branch name is on the card — and reclaim its
    worktree out from under the running agent.
    """
    for s in self._forks.values():
      if not s.closing or s.workspace is None:
        continue
      if s.workspace.branch == branch and s.workspace.project == project:
        return s
    return None

  def _live_session_for_branch(
    self, project: str, branch: str,
  ) -> "ForkSession | None":
    for s in self._forks.values():
      if s.closing or s.workspace is None:
        continue
      if s.workspace.branch == branch and s.workspace.project == project:
        return s
    return None

  async def _reclaim_after_decision(self, sess: "ForkSession") -> str:
    """Remove a closed fork's worktree once its Merge/Discard decision landed.

    Returns "" when the worktree was removed, or a sentence naming the path
    that had to be kept — an uncommitted edit appeared after the close, and
    that worktree is then the only copy of it, so it is never deleted.
    """
    kept = ""
    if sess.workspace is not None:
      kept = await asyncio.to_thread(sess.workspace.cleanup)
    if not kept:
      self._forks.pop(sess.thread_id, None)
    return (
      f" Its worktree still held uncommitted changes, so it was kept at "
      f"`{kept}`." if kept else "")

  async def close(self, thread_id: str) -> bool:
    """Close a fork: stop its agent, commit its workspace daemon-side, and post
    the Merge/Discard card. Returns False if not a live fork.

    Closing is NOT final for a writable branch: the commit lands the work on
    the branch NOW (that is the durable part — the session can die at any time),
    but the worktree is KEPT until the card's decision lands. That way a failed
    merge changes nothing, the user can fix whatever git complained about and
    click again, and `/fork close` on a fork already waiting simply re-posts
    the card. Only a successful merge or a discard reclaims the worktree and
    ends the thread.

    The commit is daemon-side because the fork's OS sandbox may block writes
    into the repo's git dir. Nothing is merged automatically: the branch
    survives and the user decides what to do with it.
    """
    sess = self._forks.get(thread_id)
    if sess is None:
      return False
    sess.close_requested = True
    if sess.steering is not None:
      sess.steering.accepting = False
    async with self._close_lock:
      return await self._close(thread_id)

  async def _close(self, thread_id: str) -> bool:
    sess = self._forks.get(thread_id)
    if sess is None:
      return False
    # Watches this branch armed must not outlive it: the worktree is about to
    # be committed (and later reclaimed) and a watch writing into it would
    # corrupt the branch's output. Stop them first and wait (bounded) — status
    # "stopped" also means no wake-up turn for a branch that is closing.
    if self._stop_watches is not None:
      try:
        await self._stop_watches(thread_id)
      except Exception as e:
        log.warning("fork: stopping branch watches failed: %s", e)
    if sess.active_seq:
      # A turn is still running. Interrupt it FIRST so it unwinds now rather
      # than holding the lock through a full model call while close waits.
      sess.interrupt_requested = True
      try:
        await sess.agent.interrupt()
      except Exception as e:
        log.warning("fork: interrupt on close failed: %s", e)
    try:
      await sess.agent.stop()
    except Exception as e:
      log.warning("fork: agent stop on close failed: %s", e)
      await self.notice(thread_id, "⚠️ The branch agent could not be stopped. Retry `/fork close`.")
      return False
    sess.closing = True
    note = "Branch closed — this thread is done."
    # The branch the merge button promises to land in; "" when unknown.
    target = ""
    committed = False
    commit_failed = False
    branch_gone = False
    kept = ""
    ws = sess.workspace
    branch_key = ws.branch if ws is not None else ""
    # Only a real branch can be deferred: a /consult branch has no work to
    # land, so it closes exactly as before (agent stopped, checkout removed).
    deferred = ws is not None and bool(ws.branch) and sess.writable
    if ws is not None:
      # Wait for an in-flight turn to unwind. agent.stop() kills the CLI, but
      # the turn task can still be writing a file; committing underneath it
      # would save a truncated file as the fork's finished output and lose the
      # rest. The bound is short on purpose: a turn already interrupted by a
      # just-closed client can hang waiting for a Result that will never
      # arrive, and /fork close must not sit there.
      locked = False
      try:
        await asyncio.wait_for(sess.lock.acquire(), timeout=10)
        locked = True
      except (asyncio.TimeoutError, TimeoutError):
        log.warning(
          "fork: turn still running 10s after stop; closing thread=%s anyway",
          sess.thread_id)
      try:
        if deferred:
          try:
            if not await asyncio.to_thread(ws.worktree_exists):
              # The checkout was removed outside Nemo (the main chat or a
              # person ran `git worktree remove` / `git branch -D`). There is
              # no work left to commit in it; what remains is whatever the
              # branch still holds. Decide from THAT, never fail on a
              # directory that cannot come back: a generic commit failure
              # kept this session registering a retry that could never
              # succeed (2026-12-22, oc_1869659d…).
              branch_present = await asyncio.to_thread(
                fork_workspace.branch_exists, ws.project, ws.branch)
              if branch_present:
                files = await asyncio.to_thread(ws.changed_files)
                committed = await asyncio.to_thread(ws.has_commits)
                target = await asyncio.to_thread(
                  fork_workspace.head_target, ws.project)
                deferred = False
                kept = await asyncio.to_thread(ws.cleanup)
                note = self._close_card_text(
                  ws, files, kept, committed, target, isolated=sess.isolated)
                if ws.branch and not kept:
                  note += (
                    "\n\nIts worktree had already been removed outside "
                    f"Nemo; only branch `{ws.branch}` remains.")
              else:
                log.warning(
                  "fork: worktree and branch %s are gone; closing thread=%s",
                  ws.branch, sess.thread_id)
                branch_gone = True
                deferred = False
                kept = await asyncio.to_thread(ws.cleanup)
                note = (
                  f"Closed — its branch `{ws.branch}` no longer exists (it "
                  "was removed outside Nemo while this fork was open). "
                  "Nothing was left to merge; the fork session has ended.")
                await asyncio.to_thread(self._forget_branch, ws.branch)
            else:
              committed = await asyncio.to_thread(
                ws.commit, f"nemo fork {sess.fork_id}: {sess.prompt0[:60]}")
              # A repeated close may create no new commit. Check the branch
              # tip so a failed or empty diff cannot finalize a pending fork.
              committed = committed or await asyncio.to_thread(ws.has_commits)
              files = await asyncio.to_thread(ws.changed_files)
              target = await asyncio.to_thread(
                fork_workspace.head_target, ws.project)
              if not committed and not files:
                # Nothing to land: there is no decision to wait on, so this is
                # a fully closed fork (checkout released, no buttons) exactly
                # as before. Deferring here would keep an empty worktree
                # forever.
                deferred = False
                kept = await asyncio.to_thread(ws.cleanup)
                note = self._close_card_text(
                  ws, files, kept, committed, target, isolated=sess.isolated)
              else:
                note = self._close_card_text(
                  ws, files, "", committed, target, isolated=sess.isolated,
                  deferred=True)
          except Exception as e:
            log.warning("fork: workspace commit failed: %s", e)
            commit_failed = True
            # The session stays registered (`closing`, no buttons): the
            # worktree is the only copy of the work, so it is kept, and a
            # repeat `/fork close` retries the commit. A `/restart` from the
            # main chat is also allowed — closing branches do not block it —
            # and the startup sweep retries then too.
            note = (
              f"An error occurred while committing the workspace ({e}). "
              f"Files are still at `{ws.path}`. `/fork close` here "
              "retries the commit (a `/restart` retries on startup).")
        else:
          try:
            files, kept, committed = await asyncio.to_thread(
              self._finalise_workspace, ws, sess)
            if ws.branch and not kept:
              # Resolve A's checkout NOW so the card can name it. A detached
              # checkout answers `@detached:<commit>`, verified at click time;
              # "" means it could not be read, and the card then offers no
              # merge button at all.
              target = await asyncio.to_thread(
                fork_workspace.head_target, ws.project)
            note = self._close_card_text(
              ws, files, kept, committed, target, isolated=sess.isolated)
          except Exception as e:
            log.warning("fork: workspace finalise failed: %s", e)
            commit_failed = True
            kept = await asyncio.to_thread(ws.cleanup)
            note = (
              "An error occurred while committing the workspace "
              f"({e}). Files are at `{kept}`.")
      finally:
        if locked:
          sess.lock.release()
    if not deferred:
      self._forks.pop(thread_id, None)
    if branch_key and (ws is None or not ws.branch):
      # cleanup() deleted the branch (nothing was written), so there is
      # nothing left for `/forks` to offer either.
      await asyncio.to_thread(self._forget_branch, branch_key)
    card_id = ""
    try:
      buttons = None
      if ws is not None and ws.branch and not branch_gone and not kept \
          and not commit_failed:
        # The branch holds the work and nothing was left behind on disk, so
        # offer the two things a user actually wants to do with it. Merging is
        # manual by design; this button IS that manual decision, never an
        # automatic one. Without a verifiable destination (git could not read
        # the checkout) there is no Merge button: a click that merged into
        # whatever happened to be checked out is exactly the surprise the
        # target exists to rule out.
        drop = encode_branch_action("fork_drop", ws.project, ws.branch, "")
        buttons = [("丢弃分支", drop, "danger")]
        if target:
          merge = encode_branch_action(
            "fork_merge", ws.project, ws.branch, target)
          buttons.insert(
            0, (merge_button_label(target), merge, "primary"))
      if commit_failed:
        title, color = "⚠️ Fork close failed", "orange"
      elif deferred or buttons:
        title, color = "🍴 Fork awaiting merge or discard", "grey"
      else:
        title = "🍴 Fork closed" if sess.writable else "🔎 Consult closed"
        color = "grey"
      card = cards.build_card(
        title, body=note, color=color, buttons=buttons,
        chat_id=sess.chat_id)
      card_id, _ = await self._ch.send_card_in_thread(sess.root_msg_id, card)
      if buttons and card_id:
        self._close_notes[card_id] = note
        if len(self._close_notes) > 20:
          self._close_notes.pop(next(iter(self._close_notes)))
    except Exception as e:
      log.debug("fork: close note failed: %s", e)
    # card= is the Merge/Discard card's own id — needed to freeze it when a
    # button is clicked, and by the e2e to address the click at a REAL card.
    log.info("fork closed: thread=%s branch=%s card=%s pending=%s",
             thread_id, ws.branch if ws else "", card_id, deferred)
    return True

  async def branch_action(
    self, action: str, card_msg_id: str,
  ) -> bool:
    """Handle a Merge / Discard button for a fork awaiting a decision.

    True means the button belonged to Nemo. A click may arrive after a daemon
    restart, so the project and branch come from the token.
    """
    decoded = decode_branch_action(action)
    if decoded is None:
      if action.startswith(_BRANCH_ACTION_PREFIXES) and card_msg_id:
        # Our button, but not a token this build accepts (a card posted by an
        # older build carries no destination). Say so instead of doing
        # nothing — the branch is fine either way.
        try:
          await self._ch.send_card_in_thread(
            card_msg_id,
            cards.build_card(
              "⚠️ Fork button expired", color="grey",
              body=(
                "This button is from an older Nemo version and no longer "
                "works. The branch and its work are untouched — close the "
                "fork again for a new card."),
              chat_id=self._chat_id))
        except Exception as e:
          log.warning("fork: expired-button notice failed: %s", e)
        return True
      return False
    async with self._close_lock:
      return await self._apply_branch_action(*decoded, card_msg_id)

  async def _apply_branch_action(
    self, kind: str, project: str, branch: str, target: str, card_msg_id: str,
  ) -> bool:
    log.info("fork branch action: %s branch=%s into=%s project=%s",
             kind, branch, target, project)
    frozen = self._close_notes.pop(card_msg_id, "")
    ok = True
    try:
      # A live fork is not a decision's business: its agent still runs, so
      # merging or dropping its branch would act on unfinished work — and the
      # token is attacker-supplied, so this is a boundary, not a nicety.
      live = self._live_session_for_branch(project, branch)
      if live is not None:
        raise fork_workspace.ForkWorkspaceError(
          f"`{branch}` belongs to a fork that is still live. Close it with "
          "`/fork close` first; this button only acts on closed forks.")
      if kind == "fork_merge":
        # `target` is what the card PROMISED; merge_branch refuses if the
        # project's checkout moved since (and returns the real target).
        target = await asyncio.to_thread(
          fork_workspace.merge_branch, project, branch, target)
        log.info("fork merged: branch=%s into=%s", branch, target)
        closed = self._session_for_branch(project, branch)
        extra = (
          await self._reclaim_after_decision(closed)
          if closed is not None else "")
        title, color = "🍴 Fork merged", "green"
        # The card is frozen after this, so the Discard button is gone by
        # design (deleting a merged branch does not undo the merge). Name the
        # command instead, so the user still has a way out.
        text = (
          f"Merged `{branch}` into `{target}`. Undo: `git reset --hard HEAD^`; "
          f"delete merged branch: `git branch -D {branch}`.{extra}")
      else:
        # The worktree (if this process still owns it) has to go BEFORE the
        # branch: git refuses to delete a branch that is checked out. A
        # worktree holding new edits is never force-removed — its refusal is
        # surfaced, because that copy is the only one.
        closed = self._session_for_branch(project, branch)
        if closed is not None:
          extra = await self._reclaim_after_decision(closed)
          if extra:
            raise fork_workspace.ForkWorkspaceError(
              "the worktree still holds uncommitted changes, so the branch "
              f"is still checked out and nothing was deleted.{extra}")
        await asyncio.to_thread(
          fork_workspace.drop_branch, project, branch)
        log.info("fork dropped: branch=%s", branch)
        title, color = "🍴 Fork discarded", "grey"
        text = f"Deleted branch `{branch}`. That work is gone."
      # A landed or deleted branch is a finished decision: drop its persisted
      # row so `/forks` stops listing it even if the branch ref survives.
      await asyncio.to_thread(self._forget_branch, branch)
    except Exception as e:
      ok = False
      log.warning("fork: branch action %s failed: %s", kind, e)
      if kind == "fork_merge":
        title, color = "⚠️ Fork merge failed", "orange"
        manual = (
          f"git merge --no-ff {branch}" if not target
          or target.startswith(fork_workspace.DETACHED_TARGET_PREFIX)
          else f"git checkout {target} && git merge --no-ff {branch}")
        kept = ("The fork is still here. "
                if self._session_for_branch(project, branch) else "")
        text = (
          f"Could not merge `{branch}`: {e}\n\n"
          f"{kept}Resolve the reported issue and click Merge again, or run "
          f"`{manual}`.")
      else:
        title, color = "⚠️ Fork discard failed", "orange"
        text = (
          f"Could not delete `{branch}`: {e}\n\n"
          "The branch is still there. Retry once its worktree is released, or "
          f"delete it by hand: `git branch -D {branch}`.")
    # Freeze the close card so its buttons cannot be clicked twice, keeping
    # the original note above the result. If the note is gone (daemon
    # restarted) post the result under the card instead.
    if frozen:
      if ok:
        card = cards.build_card(
          title, body=f"{frozen}\n\n{text}", color=color)
      else:
        # A FAILED action must not remove its own retry: put the buttons back
        # and re-key the note, so resolving the conflict and clicking Merge
        # again works instead of dead-ending on a frozen card. With no
        # verifiable target there is no retry Merge button (it could only
        # refuse again) — only Discard.
        buttons = [
          ("丢弃分支",
           encode_branch_action("fork_drop", project, branch, ""), "danger"),
        ]
        if target:
          buttons.insert(0, (
            merge_button_label(target),
            encode_branch_action("fork_merge", project, branch, target),
            "primary"))
        self._close_notes[card_msg_id] = frozen
        card = cards.build_card(title, body=f"{frozen}\n\n{text}",
                                color=color, buttons=buttons,
                                chat_id=self._chat_id)
      try:
        await self._ch.update_card(card_msg_id, card)
        return True
      except Exception as e:
        log.debug("fork: close card freeze failed: %s", e)
    if card_msg_id:
      try:
        await self._ch.send_card_in_thread(
          card_msg_id,
          cards.build_card(title, body=text, color=color,
                           chat_id=self._chat_id))
      except Exception as e:
        log.warning("fork: branch action card failed: %s", e)
    return True

  async def thread_action(
    self, action: str, card_msg_id: str = "", operator_open_id: str = "",
  ) -> bool:
    """Act on a `/forks` ``▶ n`` button: bump that branch's thread.

    Returns False when the action is not one of ours.

    Stateless for the same reason as :meth:`branch_action` — the relay forwards
    ONLY the button's ``action`` string, and the click can land long after the
    card (even after a daemon restart), so the branch's identity travels in the
    token. What the click does is post ONE line into the branch's thread,
    mentioning the clicker: the thread's reply count and unread cue in the
    group become a native tap target, which is the entry point no applink can
    provide from inside the chat that renders it (measured 2026-12-21).
    """
    decoded = decode_thread_action(action)
    if decoded is None:
      if action.startswith(FORK_OPEN_PREFIX):
        try:
          await self._ch.send_card_in_thread(
            card_msg_id,
            cards.build_card(
              "⚠️ Fork button expired", color="grey",
              body="This button is from an older Nemo version. Run `/forks` again.",
              chat_id=self._chat_id))
        except Exception as e:
          log.warning("fork: expired open-button notice failed: %s", e)
        return True
      return False
    label, root_msg_id, thread_id = decoded
    log.info("fork open action: thread=%s label=%s", thread_id, label)
    try:
      await self._ch.send_text_in_thread(
        root_msg_id, _thread_nudge(label, operator_open_id))
      return True
    except Exception as e:
      log.warning("fork: thread nudge failed (%s): %s", root_msg_id, e)
      if card_msg_id:
        try:
          await self._ch.send_card_in_thread(
            card_msg_id,
            cards.build_card(
              "⚠️ Could not open the thread", color="orange",
              body=(
                f"Could not bump the thread for `{label}`: {e}\n\n"
                "Find it in the group by its reply count."),
              chat_id=self._chat_id))
        except Exception as e2:
          log.warning("fork: open-failure card failed: %s", e2)
      return True

  @staticmethod
  def _finalise_workspace(
    ws: fork_workspace.ForkWorkspace, sess: ForkSession,
  ) -> tuple[list[str], str, bool]:
    """Commit the snapshot, list the changed files, release the worktree.

    Runs off the event loop (git + filesystem). Returns (files, kept_path,
    committed); kept_path is non-empty when the workspace could not be
    released, and ``committed`` says whether there WAS work to commit (an
    empty file list with ``committed`` true means git could not describe the
    diff, not that the fork changed nothing).
    """
    committed = ws.commit(f"nemo fork {sess.fork_id}: {sess.prompt0[:60]}")
    files = ws.changed_files()
    kept = ws.cleanup()
    return files, kept, committed

  @staticmethod
  def _close_card_text(
    ws: fork_workspace.ForkWorkspace, files: list[str], kept: str,
    committed: bool, target: str = "", *, isolated: bool = False,
    deferred: bool = False,
  ) -> str:
    if kept:
      return (
        f"Closed — worktree kept at `{kept}` (uncommitted changes; "
        f"branch `{ws.branch}`).")
    if not files:
      if committed:
        # The commit went through but `git diff` gave us nothing to list.
        # Saying "no changes" here would be a lie the user cannot check.
        text = (
          f"Work is saved on `{ws.branch}`. See the diff with "
          f"`git diff {ws.base[:12]}...{ws.branch}`.")
        # A deferred card also has to say where the worktree is and that a
        # failed merge is retryable — this shape used to return before the
        # deferred sentence, so its buttons appeared with no explanation.
        if deferred:
          return f"{text}\n\n{_DEFERRED_CLOSE_NOTE.format(path=ws.path)}"
        return text
      checkout = "isolated checkout" if isolated else "checkout"
      return f"Closed — no changes to its {checkout}; no branch kept."
    shown = "\n".join(f"- `{f}`" for f in files[:_CLOSE_CARD_MAX_FILES])
    more = (
      f"\n- …and {len(files) - _CLOSE_CARD_MAX_FILES} more"
      if len(files) > _CLOSE_CARD_MAX_FILES else "")
    # Name the destination explicitly: "当前分支" was read as the FORK's
    # branch, and the two answers are opposite directions of the merge.
    if target.startswith(fork_workspace.DETACHED_TARGET_PREFIX):
      merge_line = (
        f"Merge into the detached checkout: `git merge --no-ff {ws.branch}`")
    elif target:
      merge_line = (
        f"Merge into `{target}`: `git checkout {target} && git merge --no-ff "
        f"{ws.branch}`")
    else:
      merge_line = (
        "Project checkout unreadable at close — no Merge button; merge by "
        f"hand: `git merge --no-ff {ws.branch}`.")
    body = (
      f"Changes saved on `{ws.branch}` ({len(files)} file(s))."
      f"\n\n{shown}{more}\n\n"
      f"Review: `git diff {ws.base[:12]}...{ws.branch}`  \n"
      f"{merge_line}")
    if deferred:
      return f"{body}\n\n{_DEFERRED_CLOSE_NOTE.format(path=ws.path)}"
    return body

  async def shutdown(self) -> None:
    """Stop every live fork (daemon shutdown). Fire-and-forget safe.

    Snapshots are committed before the process exits so no work is lost; the
    worktrees themselves are reclaimed by ``fork_workspace.sweep`` on the next
    daemon start (they may still be in use while this runs).
    """
    for sess in list(self._forks.values()):
      if self._stop_watches is not None:
        try:
          await self._stop_watches(sess.thread_id)
        except Exception as e:
          log.warning("fork: shutdown watch stop failed: %s", e)
      try:
        await sess.agent.stop()
      except Exception as e:
        log.warning("fork: shutdown stop failed: %s", e)
      if sess.workspace is not None:
        try:
          await asyncio.to_thread(
            sess.workspace.commit, f"nemo fork {sess.fork_id} (daemon shutdown)")
        except Exception as e:
          log.warning("fork: shutdown commit failed: %s", e)
    self._forks.clear()
