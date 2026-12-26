"""Tests for nemo.fork — the /fork ForkManager (open / route / close).

Deterministic: fakes stand in for the channel and the fork agent, so these
cover the manager's logic without a live SDK. The workspace is real (a plain
copy of a tiny temp project), because open() builds it. End-to-end behaviour
(real fork_session branch + OS sandbox) is validated separately.
"""

import asyncio
import base64
import inspect
import os
import re
import subprocess
from unittest import mock

import pytest

from nemo import cards, fork_workspace
from nemo.channel import CardRef, Channel
from nemo.fork import ForkManager
from nemo.turn import AnswerEvent, DoneEvent, ProgressEvent


@pytest.fixture(autouse=True)
def _no_inherited_git_repo(monkeypatch):
  """Strip the caller-imposed repo from os.environ for every test.

  Under `git commit`'s hook git exports GIT_INDEX_FILE — and a WORKTREE
  checkout additionally exports GIT_DIR — pointing at the OUTER repo, so
  every nested `git -C <tmp>` subprocess below would operate on the outer
  repo instead of the temp project (the 2026-12-10 incident class; see
  AGENTS.md). Scrubbing once per test covers every current and future
  call site structurally — the per-call `env=` scrubbing is exactly what
  let this file be missed when that fix landed. Production code reached
  from the tests (fork_workspace._git_env) sees the already-scrubbed env
  and inherits it consistently.
  """
  for key in fork_workspace._GIT_ENV_LEAKS:
    monkeypatch.delenv(key, raising=False)


class _FakeForkAgent:
  def supports_steering(self):
    return False

  def __init__(self):
    self.turns = []
    self.stopped = False
    self.reply_anchor = None
    self.resets = []
    self.watch_armer = None
    self.watch_host_loop = None

  def set_watch_armer(self, armer, host_loop):
    self.watch_armer = armer
    self.watch_host_loop = host_loop

  async def bind_reply_anchor(self, anchor_msg_id):
    self.reply_anchor = anchor_msg_id

  async def run_turn(self, prompt, on_event):
    self.turns.append(prompt)
    # Emit from a worker thread — mirrors the real adapter (the renderer
    # marshals channel calls back to the loop via run_coroutine_threadsafe,
    # which would deadlock if events fired on the loop thread itself).
    def _emit():
      on_event(ProgressEvent(kind="tool", summary="Read foo.py", first=True))
      on_event(AnswerEvent("fork says hi"))
      on_event(DoneEvent(cost=0.0, usage={}, session_id="fsid"))
    await asyncio.to_thread(_emit)
    return 0.0, {}

  async def reset(self, project_dir, model, resume=""):
    self.resets.append((project_dir, model, resume))

  async def stop(self):
    self.stopped = True


class _FakeMainAgent:
  def __init__(self, supports=True, refusal=""):
    self._supports = supports
    self.refusal = refusal
    self.fork_agents = []
    self.fork_calls = []
    self.workspaces = []

  def supports_fork(self):
    return self._supports

  def full_access_refusal(self):
    return self.refusal

  async def fork(self, parent_sid, project_dir, model, workspace=None):
    self.fork_calls.append((parent_sid, project_dir, model))
    self.workspaces.append(workspace)
    if not self._supports:
      return None
    a = _FakeForkAgent()
    self.fork_agents.append(a)
    return a


class _ThreadChannel:
  deliver_reply_posts = Channel.deliver_reply_posts

  def __init__(self, threads=True):
    self._threads = threads
    self.thread_cards = []   # (anchor, card)
    self.thread_texts = []  # (anchor, text) — a /fork's last-resort answer path
    self.updates = []        # (mid, card)
    # One card transport: every turn card is a CardKit entity.
    self.previews = []       # (mid, text)
    self.streamed = []       # (mid, text)
    self.ticks = []          # (mid, content)
    self.forces = []         # the ``force`` flag of each update_turn_card
    self.reactions = []      # (op, mid, emoji_or_reaction_id)
    self._reaction_seq = 0

  async def add_reaction(self, message_id, emoji_type):
    self._reaction_seq += 1
    rid = f"r_{self._reaction_seq}"
    self.reactions.append(("add", message_id, emoji_type))
    return rid

  async def remove_reaction(self, message_id, reaction_id):
    self.reactions.append(("remove", message_id, reaction_id))

  def supports_threads(self):
    return self._threads

  async def send_card_in_thread(self, anchor, card):
    self.thread_cards.append((anchor, card))
    n = len(self.thread_cards)
    return f"om_t{n}", f"omt_{n}"

  async def send_turn_card_in_thread(self, anchor, card):
    mid, tid = await self.send_card_in_thread(anchor, card)
    return CardRef(message_id=mid, card_id=f"cid_{mid}"), tid

  async def update_card(self, mid, card):
    self.updates.append((mid, card))
    return mid

  async def update_turn_card(self, ref, card, *, force=False):
    self.updates.append((ref.message_id, card))
    self.forces.append(force)
    return ref

  async def live_turn_answer(self, ref, text, *, elapsed=0):
    self.previews.append((ref.message_id, text))

  async def stream_turn_answer(self, ref, text, *, elapsed=0):
    self.streamed.append((ref.message_id, text))
    return ref

  async def tick_entity_clock(self, ref, content, *, preview=None, answer_summary=""):
    if not ref.card_id:
      return False
    self.ticks.append((ref.message_id, content))
    return True

  async def send_text_in_thread(self, anchor, text):
    self.thread_texts.append((anchor, text))
    return "om_text"


class _TopicChannel(_ThreadChannel):
  """A topic chat: every reply-in-thread lands in ONE thread id."""

  async def send_card_in_thread(self, anchor, card):
    self.thread_cards.append((anchor, card))
    return f"om_t{len(self.thread_cards)}", "omt_topic"


def _proj(tmp_path) -> str:
  """A tiny real git project — open() snapshots it into a fork worktree.

  `/fork` is writable and requires a git repo (a non-git project is refused
  and pointed at /consult), so the fixture has to be one.
  """
  p = tmp_path / "proj"
  p.mkdir(exist_ok=True)
  (p / "app.py").write_text("print('hi')\n", encoding="utf-8")
  if (p / ".git").is_dir():
    return str(p)  # idempotent: tests may call _proj twice on one tmp_path
  subprocess.run(["git", "-C", str(p), "init", "-q"], check=True)
  subprocess.run(["git", "-C", str(p), "-c", "user.name=t", "-c",
                  "user.email=t@t", "add", "-A"], check=True)
  subprocess.run(["git", "-C", str(p), "-c", "user.name=t", "-c",
                  "user.email=t@t", "commit", "-qm", "init"], check=True)
  return str(p)


def _plain_proj(tmp_path) -> str:
  """A directory that is NOT a git repo (the /consult case)."""
  p = tmp_path / "plain"
  p.mkdir(exist_ok=True)
  (p / "app.py").write_text("print('hi')\n", encoding="utf-8")
  return str(p)


def _mgr(ch, notes, tmp_path, **kw):
  async def notify(t):
    notes.append(t)
  return ForkManager(
    ch, "oc_test", notify, fork_root=str(tmp_path / "forks"), **kw)


def test_open_creates_thread_and_runs_first_turn(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="investigate the auth flow")
    # Forked from the live parent session, in the right project.
    assert main.fork_calls == [("psid", project, "m")]
    # Root card opened as a threaded reply to the /fork message.
    assert ch.thread_cards and ch.thread_cards[0][0] == "om_fork"
    # Registered by the thread_id Lark returned (omt_1).
    assert mgr.get("omt_1") is not None
    assert mgr.count() == 1
    # Fork agent bound to the thread's root msg id (om_t1) so its nemo-send
    # media replies land in the sub-thread, not the main chat.
    assert main.fork_agents[0].reply_anchor == "om_t1"
    # First turn ran with the opening prompt.
    await asyncio.gather(*list(mgr._tasks))
    assert main.fork_agents[0].turns == ["investigate the auth flow"]
    assert notes == []  # success → no main-chat decline message
  asyncio.run(_run())


def test_a_second_fork_from_the_same_anchor_is_refused(tmp_path):
  """A branch IS its thread: a repeat `/fork` on one anchor must not replace it.

  Lark derives the thread from the anchor message, so a second root card there
  lands in the FIRST branch's thread — registering it would clobber the
  existing session (its agent is never stopped, and a deferred close's branch
  with its pending Merge/Discard card would be orphaned). The anchor is known
  before anything is built, so the refusal must cost no snapshot and no agent.
  """
  async def _run():
    ch = _TopicChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    first = mgr.get("omt_topic")
    # Simulate a deferred close: the branch is still registered, waiting on
    # its Merge/Discard card.
    first.closing = True
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="second")
    assert len(main.fork_agents) == 1      # no second agent was spawned
    assert len(main.workspaces) == 1       # no second snapshot was built
    assert main.fork_agents[0].stopped is False
    assert mgr.get("omt_topic") is first
    assert len(notes) == 1
    assert "waiting on its Merge / Discard card" in notes[0]
  asyncio.run(_run())


def test_a_second_fork_in_the_same_thread_is_refused(tmp_path):
  """The thread id is authoritative: a fresh anchor in the same thread is refused.

  A topic chat stamps every message with one thread id, so even a different
  anchor can come back with the thread a branch already owns. By then the
  attempt has an agent and a worktree, so both must be released — and the
  existing branch left untouched.
  """
  async def _run():
    ch = _TopicChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_a",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    first = mgr.get("omt_topic")
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_b",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="second")
    assert len(main.fork_agents) == 2
    second_ws = main.workspaces[1]
    assert main.fork_agents[1].stopped is True   # the refused attempt is gone
    assert not os.path.isdir(second_ws.path)     # and so is its worktree
    assert main.fork_agents[0].stopped is False
    assert mgr.get("omt_topic") is first
    assert mgr.count() == 1
    # The refusal lands in the thread, next to the branch that owns it.
    assert "already has a branch" in str(ch.thread_cards[-1][1])
    assert notes == []   # a thread-owned branch is told in its own thread
  asyncio.run(_run())


def test_control_without_the_guard_a_second_fork_replaces_the_first(tmp_path):
  """Permanent control: without the collision guard the first branch is lost.

  Pins why the guard exists — the second registration silently takes the
  thread key, and the first agent is never stopped or reachable again.
  """
  async def _run():
    ch = _TopicChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    with mock.patch.object(ForkManager, "_existing_session",
                           return_value=None):
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_a",
                     parent_sid="psid", project_dir=project, model="m",
                     prompt="first")
      await asyncio.gather(*list(mgr._tasks))
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_b",
                     parent_sid="psid", project_dir=project, model="m",
                     prompt="second")
    assert mgr.get("omt_topic").agent is main.fork_agents[1]
    assert main.fork_agents[0].stopped is False   # orphaned, still running
    assert mgr.count() == 1                       # the first is unreachable
  asyncio.run(_run())


def test_route_runs_followup_turn_on_same_fork(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=_proj(tmp_path), model="m",
                   prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    # A follow-up in the fork thread runs another turn on the SAME agent.
    assert mgr.route("omt_1", "now check the tests") is True
    await asyncio.gather(*list(mgr._tasks))
    assert main.fork_agents[0].turns == ["first", "now check the tests"]
    # Routing an unknown thread is a no-op.
    assert mgr.route("omt_unknown", "x") is False
  asyncio.run(_run())


async def _wait_for(predicate, what: str = ""):
  for _ in range(200):
    if predicate():
      return
    await asyncio.sleep(0.005)
  raise AssertionError(f"timed out waiting for {what}")


class _GatedForkAgent:
  """A fork agent whose turns block until the test releases them."""

  def supports_steering(self):
    return False

  def __init__(self):
    self.starts: list[asyncio.Event] = []
    self.releases: list[asyncio.Event] = []
    self.turns: list[str] = []

  async def bind_reply_anchor(self, _anchor):
    pass

  async def run_turn(self, prompt, on_event):
    started = asyncio.Event()
    release = asyncio.Event()
    self.starts.append(started)
    self.releases.append(release)
    self.turns.append(prompt)
    started.set()
    await release.wait()

    def _emit():
      on_event(ProgressEvent(kind="tool", summary="Read foo.py", first=True))
      on_event(AnswerEvent("answer " + prompt))
      on_event(DoneEvent(cost=0.0, usage={}, session_id="fsid"))

    await asyncio.to_thread(_emit)
    return 0.0, {}

  async def interrupt(self):
    pass

  async def stop(self):
    pass


class _GatedMainAgent:
  def __init__(self, fork_agent):
    self._agent = fork_agent

  def supports_fork(self):
    return True

  def full_access_refusal(self):
    return ""

  async def fork(self, *_a, **_kw):
    return self._agent


def test_a_branch_message_gets_thinking_then_clears_when_the_card_appears(
  tmp_path,
):
  """A message in a fork's thread gets the same THINKING reaction the main
  chat puts on an in-flight message, and it is cleared when the branch's
  working card is created — the main turn's `_ensure_card` → `_clear_ack`."""
  async def _run():
    agent = _GatedForkAgent()
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_GatedMainAgent(agent),
                   anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await _wait_for(lambda: len(agent.starts) == 1, "opening turn")
    # The opening prompt is the main chat's /fork message, not a branch
    # message — the branch adds no reaction for it.
    assert ch.reactions == []
    agent.releases[0].set()
    await asyncio.gather(*list(mgr._tasks))

    assert mgr.route("omt_1", "check the tests", message_id="om_msg") is True
    await _wait_for(
      lambda: ("add", "om_msg", "THINKING") in ch.reactions, "THINKING")
    # Still running, no working card yet → THINKING has not been removed.
    assert not [r for r in ch.reactions if r[0] == "remove"]

    agent.releases[1].set()
    await asyncio.gather(*list(mgr._tasks))
    assert [r for r in ch.reactions if r[0] == "remove"] == [
      ("remove", "om_msg", "r_1")]
    # The card was created and the reaction cleared before the turn finished.
    assert ch.thread_cards, "the turn never created its working card"
  asyncio.run(_run())


def test_a_queued_branch_message_gets_onesec_then_thinking(tmp_path):
  """A message sent while a branch turn is running waits behind the fork's
  lock: it gets the OneSecond pending ack, then swaps to THINKING when its
  turn actually starts."""
  async def _run():
    agent = _GatedForkAgent()
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_GatedMainAgent(agent),
                   anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await _wait_for(lambda: len(agent.starts) == 1, "opening turn")

    assert mgr.route("omt_1", "second", message_id="om_2") is True
    await _wait_for(
      lambda: ("add", "om_2", "OneSecond") in ch.reactions, "OneSecond")
    assert not [r for r in ch.reactions if r[2] == "THINKING"]

    agent.releases[0].set()
    await _wait_for(lambda: len(agent.starts) == 2, "second turn")
    ops = [r for r in ch.reactions if r[1] == "om_2"]
    assert ops[0] == ("add", "om_2", "OneSecond")
    assert ops.index(("remove", "om_2", "r_1")) < ops.index(
      ("add", "om_2", "THINKING"))
    agent.releases[1].set()
    await asyncio.gather(*list(mgr._tasks))
  asyncio.run(_run())


def test_the_pending_ack_moves_to_the_newest_queued_branch_message(tmp_path):
  """Like the main chat's `_ack_pending`, only the newest queued message
  carries the OneSecond pending ack; the earlier queued one loses it."""
  async def _run():
    agent = _GatedForkAgent()
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_GatedMainAgent(agent),
                   anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await _wait_for(lambda: len(agent.starts) == 1, "opening turn")

    mgr.route("omt_1", "second", message_id="om_2")
    await _wait_for(
      lambda: ("add", "om_2", "OneSecond") in ch.reactions, "first OneSecond")
    mgr.route("omt_1", "third", message_id="om_3")
    await _wait_for(
      lambda: ("add", "om_3", "OneSecond") in ch.reactions, "second OneSecond")
    assert ("remove", "om_2", "r_1") in ch.reactions

    agent.releases[0].set()
    await _wait_for(lambda: len(agent.starts) == 2, "second turn")
    # The third input is still waiting even after the second starts.
    assert ("add", "om_2", "THINKING") in ch.reactions
    assert ("remove", "om_3", "r_2") not in ch.reactions
    agent.releases[1].set()
    await _wait_for(lambda: len(agent.starts) == 3, "third turn")
    assert ("add", "om_3", "THINKING") in ch.reactions
    agent.releases[2].set()
    await asyncio.gather(*list(mgr._tasks))
  asyncio.run(_run())


def test_control_without_the_message_id_a_branch_message_gets_no_reaction(
  tmp_path,
):
  """Permanent control: pre-fix `route()` dropped the message id, so no
  reaction could be attached to a branch message at all."""
  async def _run():
    agent = _GatedForkAgent()
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    real_spawn = ForkManager._spawn_turn

    def _drop_message_id(self, sess, prompt, message_id="", *, steer=False, prompt_summary=None):
      real_spawn(self, sess, prompt, steer=steer, prompt_summary=prompt_summary)

    with mock.patch.object(ForkManager, "_spawn_turn", _drop_message_id):
      await mgr.open(isolated=False, main_agent=_GatedMainAgent(agent),
                     anchor_msg_id="om_f", parent_sid="p",
                     project_dir=_proj(tmp_path), model="m", prompt="first")
      await _wait_for(lambda: len(agent.starts) == 1, "opening turn")
      mgr.route("omt_1", "second", message_id="om_2")
      agent.releases[0].set()
      await _wait_for(lambda: len(agent.starts) == 2, "second turn")
      agent.releases[1].set()
      await asyncio.gather(*list(mgr._tasks))
    assert ch.reactions == []
  asyncio.run(_run())


def test_close_stops_agent_and_unregisters(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=_proj(tmp_path), model="m",
                   prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    assert await mgr.close("omt_1") is True
    assert main.fork_agents[0].stopped is True
    assert mgr.get("omt_1") is None
    assert mgr.count() == 0
    # Closing again / unknown thread is a no-op.
    assert await mgr.close("omt_1") is False
  asyncio.run(_run())


def test_decline_when_agent_cannot_fork(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent(supports=False)
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="", project_dir=_proj(tmp_path), model="m", prompt="x")
    assert mgr.count() == 0
    assert ch.thread_cards == []
    assert notes and "Claude or Codex" in notes[0]
  asyncio.run(_run())


def test_decline_when_channel_has_no_threads(tmp_path):
  async def _run():
    ch = _ThreadChannel(threads=False)
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="", project_dir=_proj(tmp_path), model="m", prompt="x")
    assert mgr.count() == 0
    assert main.fork_calls == []  # bailed before spinning up an agent
    assert notes and "sub-threads" in notes[0]
  asyncio.run(_run())


def test_decline_when_max_forks_reached(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path, max_forks=2)
    for i in range(2):
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id=f"om_{i}",
                     parent_sid="", project_dir=_proj(tmp_path), model="m", prompt="x")
    assert mgr.count() == 2
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_3",
                   parent_sid="", project_dir=_proj(tmp_path), model="m", prompt="x")
    assert mgr.count() == 2  # rejected
    assert notes and "Too many open branches" in notes[-1]
  asyncio.run(_run())


def test_a_default_fork_is_refused_when_the_session_asks_for_approval(tmp_path):
  """A default branch INHERITS the session's permissions, so a session that
  gates tools on user approval cannot have one: a fork turn has no channel
  of its own to show an approval card, and running it unapproved would give
  the branch MORE privilege than the chat it came from. Refused, and the
  refusal names `--isolated` (which needs no approval)."""
  async def _run():
    ch = _ThreadChannel()
    notes = []
    main = _FakeMainAgent(refusal="needs approval; use `/fork --isolated`")
    mgr = _mgr(ch, notes, tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=_proj(tmp_path),
                   model="m", prompt="x")
    assert mgr.count() == 0
    assert main.fork_calls == [], "an unapproved branch was started anyway"
    assert notes and "--isolated" in notes[-1]

    # The escape hatch still works: an ISOLATED branch needs no approval.
    await mgr.open(main_agent=main, anchor_msg_id="om_fork2",
                   parent_sid="psid", project_dir=_proj(tmp_path),
                   model="m", prompt="x", isolated=True)
    assert mgr.count() == 1
  asyncio.run(_run())


def test_control_without_the_refusal_a_limited_session_opens_a_branch(tmp_path):
  """Permanent control: the check above is what blocks the branch, not some
  other validation. With the refusal patched away the same limited session
  opens. Without the guard, the branch runs `bypassPermissions` while its
  parent asks for approval."""
  async def _run():
    ch = _ThreadChannel()
    notes = []
    main = _FakeMainAgent(refusal="needs approval")
    with mock.patch.object(main, "full_access_refusal", return_value=""):
      mgr = _mgr(ch, notes, tmp_path)
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                     parent_sid="psid", project_dir=_proj(tmp_path),
                     model="m", prompt="x")
    assert mgr.count() == 1
  asyncio.run(_run())


def test_a_close_card_does_not_call_a_default_checkout_isolated():
  """The no-changes note said "isolated checkout" for EVERY branch, which is
  false for the default (inheriting, unsandboxed) one."""
  ws = mock.Mock(branch="nemo/fork-x", base="abc123", project="/p")
  default = ForkManager._close_card_text(ws, [], "", False)
  isolated = ForkManager._close_card_text(ws, [], "", False, isolated=True)
  assert "isolated checkout" not in default
  assert "isolated checkout" in isolated


def test_interrupt_stops_in_flight_turn_renders_stopped(tmp_path):
  """The fork-scoped Stop interrupts only this fork's turn: PATCHes its card
  to Stopping → Stopped and calls the fork agent's interrupt()."""
  async def _run():
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingFork(_FakeForkAgent):
      def __init__(self):
        self.interrupted = False

      async def run_turn(self, prompt, on_event):
        def e1():
          on_event(ProgressEvent(kind="tool", summary="Read foo.py", first=True))
        await asyncio.to_thread(e1)
        started.set()
        await release.wait()
        # Real adapters emit a DoneEvent when an interrupt ends the turn.
        def e2():
          on_event(DoneEvent(cost=0.0, usage={}, session_id="fsid"))
        await asyncio.to_thread(e2)
        return 0.0, {}

      async def bind_reply_anchor(self, anchor_msg_id):
        pass

      async def interrupt(self):
        self.interrupted = True
        release.set()

      async def stop(self):
        pass

    agent = _BlockingFork()

    class _Main:
      def supports_fork(self):
        return True

      def full_access_refusal(self):
        return ""

      async def fork(self, *_a, **_kw):
        return agent

    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_Main(), anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="go")
    await asyncio.wait_for(started.wait(), 3)  # turn running, working card up
    assert mgr.get("omt_1").renderer is not None

    assert await mgr.interrupt("omt_1") is True
    assert agent.interrupted is True
    assert mgr.get("omt_1").interrupt_requested is True

    await asyncio.gather(*list(mgr._tasks))
    titles = [c.get("header", {}).get("title", {}).get("content")
              for _, c in ch.updates]
    assert "Stopping..." in titles, titles
    assert "Stopped" in titles, titles

    # interrupting an unknown thread is a no-op
    assert await mgr.interrupt("omt_nope") is False
  asyncio.run(_run())


def test_fork_working_card_has_fork_scoped_stop_button(tmp_path):
  """The fork's progress card carries a fork_stop:<thread_id> button so a
  click interrupts THIS fork, not the main turn."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    # First card opened in the thread is the working card (build_turn_card).
    _, card = ch.thread_cards[-1] if ch.thread_cards else (None, {})
    buttons = [
      e for col in card.get("body", {}).get("elements", [])
      if col.get("tag") == "column_set"
      for cc in col.get("columns", []) for e in cc.get("elements", [])
      if e.get("tag") == "button"
    ]
    vals = [b.get("value", {}).get("action", "") for b in buttons]
    assert any(v == "fork_stop:omt_1" for v in vals), vals
  asyncio.run(_run())


def test_a_fork_working_card_uses_the_entity_transport(tmp_path):
  """A fork renders the SAME card the main turn does — no header, native
  and an elapsed title on the timeline (the entity card, the only one).

  Regression: the renderer used to call ``build_turn_card`` and
  ``update_card`` directly, so BOTH branches in oc_9d7ad8e2… carried the
  legacy grey header while the main chat showed entity cards.
  """
  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))

    card = ch.thread_cards[-1][1]
    assert "header" not in card, card
    ids = [e.get("element_id") for e in card["body"]["elements"]]
    assert cards.ANSWER_ELEMENT_ID in ids
    assert cards.STATUS_ELEMENT_ID in ids
    assert cards.TIMELINE_ELEMENT_ID in ids
    buttons = [
      b for col in card["body"]["elements"]
      if col.get("tag") == "column_set"
      for cc in col.get("columns", []) for b in cc.get("elements", [])
      if b.get("tag") == "button"
    ]
    assert any(b.get("value", {}).get("action") == "fork_stop:omt_1"
               for b in buttons)
    # The answer was revealed live and then written once before Done, the
    # same two entity operations the main turn uses.
    assert any("fork says hi" in text for _, text in ch.previews)
    assert any("fork says hi" in text for _, text in ch.streamed)
    # Done is a FINAL update through the transport, and it carries the answer.
    mid, done = ch.updates[-1]
    assert mid.startswith("om_t")
    assert "fork says hi" in str(done)
    assert done["body"]["elements"][0]["header"]["title"]["content"].startswith(
      "Worked for ")
    assert done["body"]["elements"][-1]["content"] == "fork says hi"
  asyncio.run(_run())


class _NarrationAgent(_FakeForkAgent):
  """A turn that narrates, calls a tool, then answers — the ordinary shape."""

  async def run_turn(self, prompt, on_event):
    self.turns.append(prompt)

    def _emit():
      on_event(AnswerEvent("let me look at the file"))
      on_event(ProgressEvent(kind="tool", summary="Read foo.py"))
      on_event(AnswerEvent("the answer is 42"))
      on_event(DoneEvent(cost=0.0, usage={}, session_id="fsid"))

    await asyncio.to_thread(_emit)
    return 0.0, {}


class _NarrationMainAgent(_FakeMainAgent):
  async def fork(self, parent_sid, project_dir, model, workspace=None):
    self.fork_calls.append((parent_sid, project_dir, model))
    self.workspaces.append(workspace)
    a = _NarrationAgent()
    self.fork_agents.append(a)
    return a


def test_a_fork_done_card_keeps_narration_in_the_thinking_panel(tmp_path):
  """Only the LAST answer is the body; earlier assistant text must not vanish.

  The Done card used to filter every answer step out of the Thinking panel
  AND keep only the last answer as the body, so a narration block (text
  before a tool call) appeared nowhere. The main turn keeps all steps in the
  panel; the fork must too.
  """
  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_NarrationMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    return ch

  ch = asyncio.run(_run())
  _, done = ch.updates[-1]
  rendered = str(done)
  assert "let me look at the file" in rendered   # the narration
  assert "the answer is 42" in rendered           # the body


class _DeadFinalChannel(_ThreadChannel):
  """The final (force=True) card write always fails; text stays possible."""

  async def update_turn_card(self, ref, card, *, force=False):
    if force:
      raise RuntimeError("card transport dead")
    return await super().update_turn_card(ref, card, force=force)


def test_a_fork_whose_done_card_fails_still_delivers_the_answer(tmp_path):
  """The answer must not be lost just because the branch's card died.

  The main turn posts the answer as text when no card can be written; the
  fork must deliver it INSIDE its sub-thread (never at the chat root, where
  the main conversation lives).
  """
  async def _run():
    ch = _DeadFinalChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    return ch

  ch = asyncio.run(_run())
  assert ch.thread_texts == [("om_t1", "fork says hi")]


class _RacingChannel(_ThreadChannel):
  """A concurrent writer replaces the handle DURING a working-card write."""

  def __init__(self):
    super().__init__()
    self.renderer = None
    self.replacement = CardRef(message_id="om_recovered", card_id="cid_r")

  async def update_turn_card(self, ref, card, *, force=False):
    if not force:
      # Simulate the main loop's render_stopping/render_final adopting a
      # replacement while this (SDK-thread) write was in flight.
      self.renderer._card_ref = self.replacement
    return await super().update_turn_card(ref, card, force=force)


def test_a_concurrent_replacement_survives_a_stale_working_write(
  tmp_path, monkeypatch,
):
  """A write that started with ref A must not clobber a replacement ref B.

  ``_card_ref`` is written from the fork's SDK thread and the main loop (the
  stopping/terminal renders). Without compare-and-set, the SDK thread's
  ``self._card_ref = returned`` landed AFTER the loop's recovery and put the
  stale A back — the next update then hit a popped entity and posted a
  duplicate branch card.
  """
  from nemo import fork as fork_module

  created = []
  real_init = fork_module._ForkRenderer.__init__

  def _capture(self, *args, **kwargs):
    real_init(self, *args, **kwargs)
    created.append(self)

  monkeypatch.setattr(fork_module._ForkRenderer, "__init__", _capture)

  async def _run():
    ch = _RacingChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    renderer = created[-1]
    ch.renderer = renderer
    await asyncio.to_thread(renderer._update_working, True)
    return ch, renderer

  ch, renderer = asyncio.run(_run())
  assert renderer._card_ref is ch.replacement


def test_a_fork_clock_ticks_the_timeline_title(tmp_path, monkeypatch):
  """The ⏱ clock is a per-element patch on the entity card, not a rebuild."""
  from nemo import fork as fork_module

  created = []
  real_init = fork_module._ForkRenderer.__init__

  def _capture(self, *args, **kwargs):
    real_init(self, *args, **kwargs)
    created.append(self)

  monkeypatch.setattr(fork_module._ForkRenderer, "__init__", _capture)

  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    renderer = created[-1]
    # The turn is over, but a tick is still a valid operation on the card;
    # drive it directly so the assertion never races the wall clock.
    assert await renderer._elapsed_tick() is True
    assert ch.ticks and ch.ticks[-1][1].startswith("Working for ")
  asyncio.run(_run())


def test_a_fork_working_refresh_never_finalizes_the_card(tmp_path):
  """A first progress event forces an IMMEDIATE refresh, not a FINAL write.

  The local ``force`` only overrides the progress throttle. Passing it on to
  ``update_turn_card`` would mark the working entity finished: the channel
  would then skip every later elapsed tick (the ⏱ line freezes for the rest
  of the turn) and lose the edge-403 "drop, never replace" protection, so
  one edge blip at that moment posts a duplicate card. Only the terminal
  render is a final write.
  """
  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    return ch

  ch = asyncio.run(_run())
  assert ch.forces, "no turn-card updates recorded"
  assert ch.forces[0] is False, (
    "the first progress refresh was sent as a FINAL write")
  assert all(f is False for f in ch.forces[:-1])
  assert ch.forces[-1] is True, "the Done render must be final (never dropped)"


class _ManyStepAgent(_FakeForkAgent):
  """A branch turn that emits four progress steps, an answer and Done."""

  async def run_turn(self, prompt, on_event):
    self.turns.append(prompt)

    def _emit():
      on_event(ProgressEvent(kind="tool", summary="step-1", first=True))
      on_event(ProgressEvent(kind="tool", summary="step-2"))
      on_event(ProgressEvent(kind="tool", summary="step-3"))
      on_event(ProgressEvent(kind="tool", summary="step-4"))
      on_event(AnswerEvent("fork final answer"))
      on_event(DoneEvent(cost=0.0, usage={}, session_id="fsid"))

    await asyncio.to_thread(_emit)
    return 0.0, {}


class _ManyStepMainAgent(_FakeMainAgent):
  async def fork(self, parent_sid, project_dir, model, workspace=None):
    self.fork_calls.append((parent_sid, project_dir, model))
    self.workspaces.append(workspace)
    a = _ManyStepAgent()
    self.fork_agents.append(a)
    return a


def _rollover_test_limit() -> int:
  """A byte cap that fits the 2-step working card and the 3-step active
  view (two tools + the answer) but is exceeded by three progress steps."""
  def _card(steps, tool, summary="go"):
    return cards.card_content_bytes(cards.build_working_card(
      steps=steps, current_tool=tool, chat_id="oc_test", summary=summary,
      stop_action="fork_stop:omt_1"))
  s1, s2, s3, s4 = (
    cards.ThinkingStep("tool", f"step-{i}") for i in range(1, 5))
  limit = max(
    _card([s1, s2], "step-2"),
    _card([s3, s4, cards.ThinkingStep("answer", "fork final answer")], "", "fork final answer"))
  assert _card([s1, s2, s3], "step-3") > limit
  return limit


def test_a_fork_card_rolls_over_before_it_outgrows_larks_cap(
  tmp_path, monkeypatch,
):
  """A long branch turn freezes the card as "part 1" and opens a fresh one.

  Regression (2026-12-22, oc_1869659d…): the main turn has rolled over at
  the byte/element cap since day one, but the /fork renderer appended one
  timeline element per progress event with no cap at all. A 20-minute branch
  turn pushed the entity past Lark's element limit (300315), degrading it and
  losing every later refresh.
  """
  from nemo import fork as fork_module

  monkeypatch.setattr(
    fork_module.turn_cards, "TURN_CARD_ROLLOVER_BYTE_LIMIT",
    _rollover_test_limit())
  monkeypatch.setattr(
    fork_module.turn_cards, "CARDKIT_PROGRESS_MIN_INTERVAL", 0.0)

  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_ManyStepMainAgent(),
                   anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    return ch

  ch = asyncio.run(_run())
  # thread_cards[0] is the branch's opening root card; [1:] are working cards.
  assert ch.thread_cards[0][0] == "om_f"
  working = ch.thread_cards[1:]
  assert len(working) == 2, "the turn must roll over onto a second card"
  assert all(anchor == "om_t1" for anchor, _ in working)
  first_card, second_card = working[0][1], working[1][1]
  assert first_card["config"]["summary"]["content"] == "go"
  rendered_first, rendered_second = str(first_card), str(second_card)

  # The frozen part carries an "Earlier progress · part 1" header and was
  # written as FINAL (force=True), so it can never be dropped.
  frozen_idx = [
    i for i, (mid, card) in enumerate(ch.updates)
    if mid == "om_t2"
    and card.get("header", {}).get("title", {}).get("content", "").startswith(
      "Earlier progress")]
  assert len(frozen_idx) == 1
  frozen_update = frozen_idx[0]
  assert ch.forces[frozen_update] is True
  frozen_rendered = str(ch.updates[frozen_update][1])
  assert "part 1" in frozen_rendered
  assert "step-1" in frozen_rendered and "step-2" in frozen_rendered

  # The new card starts from the step that moved over — never empty, never
  # repeating the frozen part.
  assert "step-3" in rendered_second
  assert "step-1" not in rendered_second and "step-2" not in rendered_second

  # Later updates (step-4, answer, Done) all target the NEW card, and Done
  # thinks only about the active part.
  later = [mid for mid, _ in ch.updates[frozen_update + 1:]]
  assert later and all(mid == "om_t3" for mid in later)
  done_mid, done = ch.updates[-1]
  assert done_mid == "om_t3"
  assert done["config"]["summary"]["content"] == "fork final answer"
  done_rendered = str(done)
  assert "fork final answer" in done_rendered
  assert "step-3" in done_rendered and "step-4" in done_rendered
  assert "step-1" not in done_rendered and "step-2" not in done_rendered


def test_control_without_the_card_cap_a_long_branch_turn_never_rolls_over(
  tmp_path, monkeypatch,
):
  """Permanent control: with the rollover check disabled the same many-step
  turn keeps ONE working card for its whole life — the unbounded growth the
  fix prevents."""
  from nemo import fork as fork_module

  monkeypatch.setattr(
    fork_module.turn_cards, "CARDKIT_PROGRESS_MIN_INTERVAL", 0.0)
  monkeypatch.setattr(
    fork_module.cards, "card_exceeds_rollover", lambda *a, **k: False)

  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_ManyStepMainAgent(),
                   anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    return ch

  ch = asyncio.run(_run())
  working = ch.thread_cards[1:]
  assert len(working) == 1
  assert all(mid == "om_t2" for mid, _ in ch.updates)


def test_control_without_the_transport_choice_a_fork_card_has_a_header(
  tmp_path, monkeypatch,
):
  """Permanent control: force the old unconditional legacy builder and the
  fork card regains the header — proving the selection is what removes it."""
  from nemo import fork as fork_module

  def _legacy_only(*, elapsed=0, summary="", **kwargs):
    return fork_module.cards.build_turn_card(
      "working", elapsed=elapsed, **kwargs)

  monkeypatch.setattr(
    fork_module.cards, "build_working_card", _legacy_only)

  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    card = ch.thread_cards[-1][1]
    assert card.get("header", {}).get("title", {}).get("content")
  asyncio.run(_run())


def test_open_gives_each_fork_its_own_writable_workspace(tmp_path):
  """A fork never sees the live project dir as writable: it gets its own
  snapshot, and writing there leaves the project untouched."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="change the greeting")
    await asyncio.gather(*list(mgr._tasks))

    spec = main.workspaces[0]
    assert spec is not None, "open() must hand the fork an isolated workspace"
    assert spec.path != project
    assert os.path.isdir(spec.path)
    # The snapshot is a real checkout: existing files are there to edit.
    assert os.path.isfile(os.path.join(spec.path, "app.py"))

    # A write inside the workspace is what a fork does; the project must not
    # change. This is the whole point of the isolation.
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    with open(os.path.join(project, "app.py"), encoding="utf-8") as f:
      assert f.read() == "print('hi')\n"

    # A second fork gets its OWN snapshot, not the first one's.
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fork2",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="other task")
    assert main.workspaces[1].path != spec.path
  asyncio.run(_run())


def test_a_branch_inherits_parent_settings_unless_isolated(tmp_path):
  """The spec handed to the adapter decides the sandbox: `/fork` INHERITS the
  parent session (full access), `/fork --isolated` opts back into the OS
  sandbox + edit guard. The root card states which one the user got."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_inherit",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="install and test")
    assert main.workspaces[0].full_access is True
    assert "read-only by instruction" in repr(ch.thread_cards[0][1])

    await mgr.open(main_agent=main, anchor_msg_id="om_iso",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="review only", isolated=True)
    assert main.workspaces[1].full_access is False
    sessions = list(mgr._forks.values())
    assert [s.isolated for s in sessions] == [False, True]
    await asyncio.gather(*list(mgr._tasks))
  asyncio.run(_run())


def test_open_requires_the_confinement_mode_to_be_stated(tmp_path):
  """`isolated` has no default: it decides whether the branch is confined, so
  a caller must state it. A default would silently pick a privilege level for
  whichever caller forgot it (the e2e greps the resulting `mode`)."""
  import inspect
  sig = inspect.signature(ForkManager.open)
  assert sig.parameters["isolated"].default is inspect.Parameter.empty

  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    with pytest.raises(TypeError):
      await mgr.open(  # type: ignore[call-arg]
        main_agent=_FakeMainAgent(), anchor_msg_id="om_f", parent_sid="p",
        project_dir=str(tmp_path), model="m", prompt="x")
  asyncio.run(_run())


def test_the_reported_mode_matches_the_branch_confinement(tmp_path, caplog):
  """The logged `mode` (which the e2e greps) and the spec the adapter reads
  come from one value, so they cannot disagree about what actually ran."""
  import logging as _logging

  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    with caplog.at_level(_logging.INFO, logger="nemo.fork"):
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_a",
                     parent_sid="psid", project_dir=project, model="m",
                     prompt="a")
      await mgr.open(isolated=True, main_agent=main, anchor_msg_id="om_b",
                     parent_sid="psid", project_dir=project, model="m",
                     prompt="b")
    modes = re.findall(r"fork opened: .* mode=(\S+)", caplog.text)
    assert modes == ["inherit", "isolated"]
    assert [w.full_access for w in main.workspaces] == [True, False]
    sessions = list(mgr._forks.values())
    assert [s.isolated for s in sessions] == [False, True]
    await asyncio.gather(*list(mgr._tasks))

  asyncio.run(_run())


def test_a_fresh_branch_starts_with_no_parent_session(tmp_path):
  """`/fork --fresh` still gets a workspace, but NO parent transcript: the
  adapter must be asked to fork from an empty session id (Claude then starts
  a new transcript instead of branching the parent's)."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_fresh",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="start from scratch", fresh=True)
    assert main.fork_calls == [("", project, "m")], main.fork_calls
    # The workspace (project snapshot) is still created — fresh context does
    # not mean fresh files.
    assert main.workspaces[0] is not None
    assert os.path.isfile(os.path.join(main.workspaces[0].path, "app.py"))
    # The thread's opening card says so, so the user is not surprised when
    # the branch asks what they are talking about.
    assert "Clean context" in repr(ch.thread_cards[0][1])
    await asyncio.gather(*list(mgr._tasks))
    assert notes == []
  asyncio.run(_run())


def test_a_normal_branch_still_inherits_the_parent_session(tmp_path):
  """Control: the default branch keeps the parent context (`--fresh` must be
  opt-in, not a change of /fork's semantics)."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_inh",
                   parent_sid="psid", project_dir=project, model="m",
                   prompt="continue what we discussed")
    assert main.fork_calls == [("psid", project, "m")]
    assert "Shares" in repr(ch.thread_cards[0][1])
    await asyncio.gather(*list(mgr._tasks))
  asyncio.run(_run())


def test_a_non_git_project_is_refused_and_points_at_consult(tmp_path):
  """`/fork` is writable and works on a git branch. A non-git project has no
  branch to review or merge back from, so it is REFUSED (not silently made
  read-only) with a pointer to /consult."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_plain_proj(tmp_path),
                   model="m", prompt="go")
    assert mgr.count() == 0
    assert ch.thread_cards == []
    assert main.fork_calls == [], "no agent may be started for a refusal"
    assert notes and "not a git repository" in notes[0]
    assert "/consult" in notes[0]
  asyncio.run(_run())


def test_consult_opens_a_read_only_branch_without_a_workspace(tmp_path):
  """`/consult` IS the old read-only branch: no workspace, and the adapter is
  asked to fork with workspace=None (read-only sandbox)."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_c",
                   parent_sid="p", project_dir=_plain_proj(tmp_path),
                   model="m", prompt="review this", writable=False)
    await asyncio.gather(*list(mgr._tasks))
    assert mgr.count() == 1
    assert main.workspaces == [None]
    assert notes == []
    sess = mgr.get("omt_1")
    assert sess.writable is False
    title = ch.thread_cards[0][1]["header"]["title"]["content"]
    assert "Consult" in title
  asyncio.run(_run())


def test_close_reports_the_branch_a_fork_left_its_work_on(tmp_path):
  """Closing a writable fork reports the branch and how to review it; the
  rewrite lands in a real commit, so the work is never lost."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    spec = main.workspaces[0]
    branch = spec.branch
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    assert await mgr.close("omt_1") is True
    body = str(ch.thread_cards[-1][1])
    assert branch in body, body
    assert "git merge" in body, body
    # The work survives on the branch even though the worktree is released.
    shown = subprocess.run(["git", "-C", project, "show",
                            f"{branch}:app.py"],
                           capture_output=True, text=True, check=True).stdout
    assert "changed by fork" in shown
  asyncio.run(_run())


def test_notice_posts_into_the_branch_thread(tmp_path):
  """A refusal/help line must land in the branch's own thread — answering in
  the main chat would put the text next to no question."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    before = len(ch.thread_cards)
    await mgr.notice("omt_1", "`/model` is a main-chat command")
    assert len(ch.thread_cards) == before + 1
    assert "main-chat command" in str(ch.thread_cards[-1][1])
    # Unknown thread → no card, no crash.
    await mgr.notice("omt_nope", "x")
    assert len(ch.thread_cards) == before + 1
  asyncio.run(_run())


def test_shutdown_stops_all_forks(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    for i in range(2):
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id=f"om_{i}",
                     parent_sid="", project_dir=_proj(tmp_path), model="m", prompt="x")
    await asyncio.gather(*list(mgr._tasks))
    await mgr.shutdown()
    assert mgr.count() == 0
    assert all(a.stopped for a in main.fork_agents)
  asyncio.run(_run())


# -- close-card Merge / Discard buttons --------------------------------------


def _card_buttons(card) -> list[tuple[str, str]]:
  """(label, action) for every button in a simple card body."""
  out = []
  for el in card.get("body", {}).get("elements", []):
    if el.get("tag") != "column_set":
      continue
    for col in el.get("columns", []):
      for btn in col.get("elements", []):
        out.append((btn["text"]["content"], btn["value"]["action"]))
  return out


def _closed_fork_with_changes(tmp_path):
  """Open a fork, edit its checkout, close it. Returns (ch, mgr, project,
  branch, close_card_id).

  The session stays registered (the worktree waits on the Merge/Discard card),
  which is what a failed merge relies on — see ``mgr.get("omt_1")``."""
  async def _setup():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    spec = main.workspaces[0]
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    assert await mgr.close("omt_1") is True
    card_id = next(iter(mgr._close_notes))
    return ch, mgr, project, spec.branch, card_id
  return asyncio.run(_setup())


def test_branch_action_token_round_trips(tmp_path):
  from nemo.fork import decode_branch_action, encode_branch_action
  action = encode_branch_action("fork_drop", "/a b/项目|repo", "nemo/fork-x", "")
  assert decode_branch_action(action) == (
    "fork_drop", "/a b/项目|repo", "nemo/fork-x", "")
  # A merge token also carries the branch the card promised to land in.
  action = encode_branch_action("fork_merge", "/p", "nemo/fork-x", "main")
  assert decode_branch_action(action) == (
    "fork_merge", "/p", "nemo/fork-x", "main")
  # A two-line token was written by an older build: it names no destination,
  # so it is REJECTED rather than executed unverified.
  old = "fork_merge:" + base64.urlsafe_b64encode(
    b"/p\nnemo/fork-x").decode("ascii").rstrip("=")
  assert decode_branch_action(old) is None
  # Not our action / garbage → None, never an exception.
  assert decode_branch_action("model_switch:x") is None
  assert decode_branch_action("fork_merge:!!!not base64!!!") is None
  assert decode_branch_action("fork_merge:") is None


def test_a_button_from_an_older_build_is_refused_with_a_notice(tmp_path):
  """Two-line tokens are not supported, so an old card's click must not merge
  unverified. It decodes to nothing: the branch is untouched, the card stays
  live, and the user is told the button is stale instead of getting silence."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  old = "fork_merge:" + base64.urlsafe_b64encode(
    f"{project}\n{branch}".encode("utf-8")).decode("ascii").rstrip("=")
  before = len(ch.thread_cards)

  assert asyncio.run(mgr.branch_action(old, card_id)) is True

  assert len(ch.thread_cards) == before + 1
  assert "older Nemo version" in str(ch.thread_cards[-1][1])
  assert card_id in mgr._close_notes, "the card must stay live, not freeze"
  shown = subprocess.run(["git", "-C", project, "show", "HEAD:app.py"],
                         capture_output=True, text=True, check=True).stdout
  assert "changed by fork" not in shown, "an old token must not merge"


def test_close_card_offers_merge_and_discard_for_a_kept_branch(tmp_path):
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  assert card_id
  assert "Fork awaiting merge or discard" in str(ch.thread_cards[-1][1])
  current = subprocess.run(
    ["git", "-C", project, "rev-parse", "--abbrev-ref", "HEAD"],
    capture_output=True, text=True, check=True).stdout.strip()
  labels = [label for label, _ in _card_buttons(ch.thread_cards[-1][1])]
  # The button NAMES the branch it merges into — "当前分支" was ambiguous.
  assert labels == [f"合并到 {current}", "丢弃分支"]
  from nemo.fork import decode_branch_action
  actions = {decode_branch_action(a) for _, a in
             _card_buttons(ch.thread_cards[-1][1])}
  assert ("fork_merge", project, branch, current) in actions
  assert ("fork_drop", project, branch, "") in actions


def test_no_buttons_when_the_fork_changed_nothing(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=_FakeMainAgent(), anchor_msg_id="om_f",
                   parent_sid="p", project_dir=_proj(tmp_path), model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    assert await mgr.close("omt_1") is True
    assert _card_buttons(ch.thread_cards[-1][1]) == []
  asyncio.run(_run())


def test_a_failed_diff_never_reads_as_a_fork_that_changed_nothing():
  """When the commit went through but `git diff` listed nothing (a git
  failure), the card must not claim the fork made no changes — the branch
  exists and holds work the user would then never look at."""

  class _Ws:
    branch = "nemo/fork-z"
    base = "0123456789abcdef"

  text = ForkManager._close_card_text(_Ws(), [], "", True)
  assert "no changes" not in text
  assert "Work is saved" in text
  assert "nemo/fork-z" in text
  # Control: nothing committed really is "no changes".
  plain = ForkManager._close_card_text(_Ws(), [], "", False)
  assert "no changes" in plain


def test_merge_button_merges_the_branch_and_freezes_the_card(tmp_path):
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  shown = subprocess.run(["git", "-C", project, "show", "HEAD:app.py"],
                         capture_output=True, text=True, check=True).stdout
  assert "changed by fork" in shown
  # The card is PATCHed in place: original note kept, buttons gone.
  mid, card = ch.updates[-1]
  assert mid == card_id
  assert "Merged" in str(card)
  assert "Changes saved" in str(card)  # the original close note
  # The Discard button is gone (deleting a merged branch would not undo the
  # merge), so the card names the command that still works.
  assert "git branch -D" in str(card)
  assert _card_buttons(card) == []
  assert card_id not in mgr._close_notes


def test_close_keeps_the_worktree_until_the_decision_lands(tmp_path):
  """Closing is not final for a writable branch: the commit lands the work on
  the branch immediately (durable), but the worktree stays on disk until the
  Merge/Discard card is answered — so a failed merge can be fixed in place and
  retried instead of dead-ending on a swept workspace."""
  ch = _ThreadChannel()
  main = _FakeMainAgent()
  project = _proj(tmp_path)

  async def _run():
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m",
                   prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    ws = main.workspaces[0]
    with open(os.path.join(ws.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('from the fork')\n")
    assert await mgr.close("omt_1") is True
    return mgr, ws

  mgr, ws = asyncio.run(_run())
  assert os.path.isdir(ws.path), "the worktree must survive the close"
  sess = mgr.get("omt_1")
  assert sess is not None and sess.closing, "the fork is waiting on the card"
  # The work is already committed to the branch — the durable part happened.
  shown = subprocess.run(
    ["git", "-C", ws.path, "show", f"{ws.branch}:app.py"],
    capture_output=True, text=True, check=True).stdout
  assert "from the fork" in shown
  # And the card says so, naming the kept worktree.
  assert "worktree stays at" in str(ch.thread_cards[-1][1])


def test_a_merge_click_reclaims_the_worktree_and_ends_the_fork(tmp_path):
  """The decision is what makes the close real: a successful merge removes the
  worktree and unregisters the fork, leaving only HEAD and the branch."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  sess = mgr.get("omt_1")
  assert sess is not None and os.path.isdir(sess.workspace.path)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  assert not os.path.exists(sess.workspace.path), "the worktree is reclaimed"
  assert mgr.get("omt_1") is None, "the fork is no longer live"


def test_a_discard_click_reclaims_the_worktree_then_deletes_the_branch(tmp_path):
  """Order matters: the worktree has to go before the branch, or git refuses
  to delete a branch it still has checked out."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  sess = mgr.get("omt_1")
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_drop:"))

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  assert not os.path.exists(sess.workspace.path)
  assert mgr.get("omt_1") is None
  refs = subprocess.run(
    ["git", "-C", project, "branch", "--list", branch],
    capture_output=True, text=True, check=True).stdout
  assert refs.strip() == ""


def test_a_message_in_a_closed_forks_thread_never_reaches_the_stopped_agent(
  tmp_path,
):
  """The model process is gone once the fork closes, but the thread is still
  routable (its worktree waits on the card). A message there must be answered
  with a notice — not a turn on a dead agent, and not misfiled into the main
  conversation."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  agent = mgr.get("omt_1").agent

  async def _run():
    assert mgr.route("omt_1", "still there?") is True
    await asyncio.gather(*list(mgr._tasks))

  asyncio.run(_run())
  assert agent.turns == ["go"], "no new turn may run on the stopped agent"
  assert "waiting on the Merge / Discard card" in str(ch.thread_cards[-1][1])


def test_closing_an_already_closed_fork_re_posts_the_card(tmp_path):
  """`/fork close` is idempotent and is the recovery path when the card could
  not be posted the first time: it re-posts a fresh Merge/Discard card."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  before = len(ch.thread_cards)

  assert asyncio.run(mgr.close("omt_1")) is True

  assert len(ch.thread_cards) == before + 1
  actions = [a for _, a in _card_buttons(ch.thread_cards[-1][1])]
  assert any(a.startswith("fork_merge:") for a in actions)
  assert any(a.startswith("fork_drop:") for a in actions)


def test_a_failed_merge_leaves_the_fork_and_its_card_live_for_a_retry(tmp_path):
  """git refusing a merge (here: the user's own uncommitted edit sits in the
  file the merge writes) is not the end of the fork. Nothing is stashed or
  merged for them, the fork and its worktree stay in place, and the card keeps
  its buttons so they can resolve it and click again."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))
  def git(*args):
    return subprocess.check_output(["git", "-C", project, *args], text=True)

  # The target has advanced, so the first attempt gets through the sync and
  # reaches the landing before Git detects the overlapping uncommitted edit.
  git("commit", "--allow-empty", "-qm", "advance target")
  target_tip = git("rev-parse", "HEAD")
  fork_tip = git("rev-parse", branch)
  worktrees = git("worktree", "list", "--porcelain")
  session = mgr.get("omt_1")
  # The user's uncommitted edit collides with what the fork committed.
  with open(os.path.join(project, "app.py"), "w", encoding="utf-8") as f:
    f.write("user edit\n")

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  mid, card = ch.updates[-1]
  assert mid == card_id
  shown = str(card)
  assert "Fork merge failed" in shown
  assert "Could not merge" in shown
  assert "The fork is still here" in shown
  assert len(_card_buttons(card)) == 2, "Merge and Discard stay clickable"
  assert card_id in mgr._close_notes, "the note is re-keyed for the retry"
  # Nothing was merged, nothing was stashed, and the edit is untouched.
  committed = subprocess.run(["git", "-C", project, "show", "HEAD:app.py"],
                             capture_output=True, text=True, check=True).stdout
  assert "changed by fork" not in committed
  with open(os.path.join(project, "app.py"), encoding="utf-8") as f:
    assert f.read() == "user edit\n"
  stash = subprocess.run(["git", "-C", project, "stash", "list"],
                         capture_output=True, text=True, check=True).stdout
  assert stash.strip() == ""
  # The fork itself is still known: its worktree waits on the decision.
  assert mgr.get("omt_1") is session and session.closing
  assert git("rev-parse", "HEAD") == target_tip
  assert git("rev-parse", branch) == fork_tip
  assert git("worktree", "list", "--porcelain") == worktrees

  # A repeated close must keep the pending fork even if the diff read fails.
  with mock.patch.object(fork_workspace.ForkWorkspace, "changed_files",
                         return_value=[]):
    assert asyncio.run(mgr.close("omt_1")) is True
  assert mgr.get("omt_1") is session
  assert "Fork awaiting merge or discard" in str(ch.thread_cards[-1][1])

  git("restore", "--", "app.py")
  assert asyncio.run(mgr.branch_action(action, card_id)) is True
  assert "Fork merged" in str(ch.updates[-1][1])
  assert "changed by fork" in git("show", "HEAD:app.py")
  assert mgr.get("omt_1") is None
  assert not os.path.exists(session.workspace.path)


def test_control_a_plain_merge_error_still_offers_the_retry_buttons(tmp_path):
  """Permanent control: the failure card must re-arm the buttons and re-key
  the note — without that, one failed merge dead-ends on a frozen card."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))
  boom = fork_workspace.ForkWorkspaceError(
    "error: Your local changes to the following files would be overwritten")
  with mock.patch.object(fork_workspace, "merge_branch", side_effect=boom):
    assert asyncio.run(mgr.branch_action(action, card_id)) is True
  _, card = ch.updates[-1]
  shown = str(card)
  assert "Fork merge failed" in shown
  assert len(_card_buttons(card)) == 2
  assert card_id in mgr._close_notes


def test_the_merge_button_names_the_branch_it_merges_into(tmp_path):
  """The label is the DESTINATION branch, not "当前分支": the two readings
  point in opposite directions (merge the fork in, vs. merge into the fork),
  which is exactly what the user asked about."""
  from nemo.fork import merge_button_label
  assert merge_button_label("a") == "合并到 a"
  assert merge_button_label("release/2.0") == "合并到 release/2.0"
  # A detached checkout has no branch name to promise: name the detached HEAD
  # rather than an ambiguous "当前分支".
  assert merge_button_label("@detached:" + "a" * 40) == "合并到游离 HEAD"
  # No target at all (git could not read the checkout) says the target is
  # unknown instead of implying one — there is no merge button in that case.
  assert merge_button_label("") == "合并（目标未指定）"


def test_a_close_card_on_a_detached_checkout_names_the_detached_head(tmp_path):
  """A detached checkout has no branch name, but the label must still not
  fall back to the ambiguous "当前分支" — it says detached, and the token
  carries the COMMIT it was on, so the click verifies that commit."""
  async def _setup():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_d", parent_sid="p",
                   project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    spec = main.workspaces[0]
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    subprocess.run(["git", "-C", project, "checkout", "-q", "--detach"],
                   check=True)
    sha = subprocess.run(["git", "-C", project, "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert await mgr.close("omt_1") is True
    card_id = next(iter(mgr._close_notes))
    return ch, mgr, project, spec.branch, card_id, sha

  ch, mgr, project, branch, card_id, sha = asyncio.run(_setup())

  buttons = _card_buttons(ch.thread_cards[-1][1])
  assert buttons[0][0] == "合并到游离 HEAD"
  from nemo.fork import decode_branch_action
  actions = {decode_branch_action(a) for _, a in buttons}
  assert ("fork_merge", project, branch, f"@detached:{sha}") in actions

  # Clicking still works: the merge lands on the detached checkout.
  action = next(a for _, a in buttons if a.startswith("fork_merge:"))
  assert asyncio.run(mgr.branch_action(action, card_id)) is True
  assert "Merged" in str(ch.updates[-1][1])
  shown = subprocess.run(
    ["git", "-C", project, "show", "HEAD:app.py"],
    capture_output=True, text=True, check=True).stdout
  assert "changed by fork" in shown


def test_a_merge_refuses_when_the_checkout_moved_since_the_card(tmp_path):
  """The card promised `a`; the user then checked out another branch. The
  click must REFUSE rather than silently merge into the branch they did not
  pick — the branch, the worktree and the index all stay untouched."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  subprocess.run(["git", "-C", project, "checkout", "-q", "-b", "other"],
                 check=True)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  card = ch.updates[-1][1]
  assert "Could not merge" in str(card)
  assert "`other`" in str(card)          # names where the checkout actually is
  # The retry keeps the original promise, so switching back makes it work.
  assert card_id in mgr._close_notes
  assert [label for label, _ in _card_buttons(card)][0].startswith("合并到 ")
  # Nothing landed anywhere: `other` still has the pre-fork file, and the
  # fork's branch still exists with its work.
  shown = subprocess.run(["git", "-C", project, "show", "other:app.py"],
                         capture_output=True, text=True, check=True).stdout
  assert "changed by fork" not in shown
  listed = subprocess.run(["git", "-C", project, "branch", "--list", branch],
                          capture_output=True, text=True, check=True).stdout
  assert listed.strip() != ""


def test_control_without_the_promised_target_it_merges_wherever_you_are(
  tmp_path,
):
  """Pins the guard above by patching it out: with the expected target
  ignored, the SAME click lands the merge on whatever is checked out — the
  silent surprise the promise exists to prevent."""
  from unittest import mock

  from nemo import fork_workspace

  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  subprocess.run(["git", "-C", project, "checkout", "-q", "-b", "other"],
                 check=True)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))

  real = fork_workspace.merge_branch

  def _ignore_the_promise(project: str, branch: str,
                          expected_target: str) -> str:
    # Pretend the card promised where the checkout is NOW — i.e. no
    # verification — which is what the guard exists to prevent.
    return real(project, branch, fork_workspace.head_target(project))

  with mock.patch.object(fork_workspace, "merge_branch", _ignore_the_promise):
    assert asyncio.run(mgr.branch_action(action, card_id)) is True

  shown = subprocess.run(["git", "-C", project, "show", "other:app.py"],
                         capture_output=True, text=True, check=True).stdout
  assert "changed by fork" in shown


def test_discard_button_deletes_the_branch(tmp_path):
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_drop:"))

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  listed = subprocess.run(["git", "-C", project, "branch", "--list", branch],
                          capture_output=True, text=True, check=True).stdout
  assert listed.strip() == ""
  assert "Deleted branch" in str(ch.updates[-1][1])


def test_a_failed_action_reports_instead_of_raising(tmp_path):
  """The branch is gone (already merged and deleted elsewhere): the click
  must explain, not crash, and must not claim success."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  # "Elsewhere" is literal: the worktree is released first, because git will
  # not delete a branch that is still checked out.
  mgr.get("omt_1").workspace.cleanup()
  subprocess.run(["git", "-C", project, "branch", "-D", branch], check=True,
                 capture_output=True)
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_merge:"))

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  card = ch.updates[-1][1]
  assert "Could not merge" in str(card)
  assert "no longer exists" in str(card)
  # A failed action puts its buttons BACK: the user can retry (or discard)
  # instead of being dead-ended on a frozen card.
  current = subprocess.run(
    ["git", "-C", project, "rev-parse", "--abbrev-ref", "HEAD"],
    capture_output=True, text=True, check=True).stdout.strip()
  assert [label for label, _ in _card_buttons(card)] == [
    f"合并到 {current}", "丢弃分支"]
  assert card_id in mgr._close_notes


def test_an_action_on_a_card_we_no_longer_know_posts_a_result(tmp_path):
  """After a daemon restart the note map is empty; the button still works and
  posts its result under the card rather than silently doing nothing."""
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  mgr._close_notes.clear()
  action = next(a for _, a in _card_buttons(ch.thread_cards[-1][1])
                if a.startswith("fork_drop:"))
  before = len(ch.updates)

  assert asyncio.run(mgr.branch_action(action, card_id)) is True

  assert len(ch.updates) == before            # no PATCH...
  assert "Deleted branch" in str(ch.thread_cards[-1][1])  # ...a new card


def test_an_interrupt_pinned_to_an_ended_turn_never_kills_the_follow_up(
  tmp_path,
):
  """`/esc <text>` spawns the interrupt and routes the follow-up immediately.
  By the time the interrupt task runs, the old turn may be over and the new
  one holding the lock — the interrupt must be dropped, not sent to the new
  turn."""
  from nemo.fork import ForkSession

  class _Agent:
    def __init__(self):
      self.interrupts = 0

    async def interrupt(self):
      self.interrupts += 1
      return True

  async def _run():
    agent = _Agent()
    mgr = _mgr(_ThreadChannel(), [], tmp_path)
    sess = ForkSession(
      agent=agent, root_msg_id="om_r", thread_id="omt_x",
      chat_id="oc_test", prompt0="go")
    sess.active_seq = 3        # the follow-up turn took the lock
    mgr._forks["omt_x"] = sess

    dropped = await mgr.interrupt("omt_x", expect_seq=2)

    # No expect_seq (the Stop button) still interrupts whatever is running.
    stopped = await mgr.interrupt("omt_x")
    return dropped, stopped, agent.interrupts

  dropped, stopped, interrupts = asyncio.run(_run())
  assert dropped is False, "a pinned interrupt for an ended turn must be dropped"
  assert stopped is True
  assert interrupts == 1, "only the unpinned stop reached the agent"


def test_clear_forgets_this_branch_only(tmp_path):
  """`/clear` in a branch resets THAT branch's conversation: its agent
  reconnects with no session id, while the branch itself (workspace, branch,
  main chat) is untouched."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    proj = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f", parent_sid="p",
                   project_dir=proj, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    agent = main.fork_agents[0]

    assert await mgr.clear("omt_1") is True
    assert agent.resets == [(proj, "m", "")]
    # Still a live branch, and still remembers where it runs.
    sess = mgr.get("omt_1")
    assert sess is not None and sess.project_dir == proj and sess.model == "m"
    # An unknown thread is a no-op, not an error.
    assert await mgr.clear("omt_nope") is False

    text = " ".join(str(c) for _a, c in ch.thread_cards)
    assert "Branch context cleared" in text
  asyncio.run(_run())


def test_clear_waits_for_the_running_turn_instead_of_killing_it(tmp_path):
  """The main chat DEFERS `/clear` until the turn ends; a branch does the
  same by waiting on its per-branch lock. Resetting mid-turn would rip the
  client out from under an in-flight answer."""
  async def _run():
    started = asyncio.Event()
    release = asyncio.Event()

    class _Blocking(_FakeForkAgent):
      def __init__(self):
        self.resets = []
        self.interrupted = False

      async def run_turn(self, prompt, on_event):
        def e1():
          on_event(ProgressEvent(kind="tool", summary="Read foo.py", first=True))
        await asyncio.to_thread(e1)
        started.set()
        await release.wait()

        def e2():
          on_event(DoneEvent(cost=0.0, usage={}, session_id="fsid"))
        await asyncio.to_thread(e2)
        return 0.0, {}

      async def bind_reply_anchor(self, _anchor):
        pass

      async def interrupt(self):
        self.interrupted = True
        release.set()

      async def stop(self):
        pass

      async def reset(self, project_dir, model, resume=""):
        self.resets.append((project_dir, model, resume))

    agent = _Blocking()

    class _Main:
      def supports_fork(self):
        return True

      def full_access_refusal(self):
        return ""

      async def fork(self, *_a, **_kw):
        return agent

    mgr = _mgr(_ThreadChannel(), [], tmp_path)
    proj = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=_Main(), anchor_msg_id="om_f", parent_sid="p",
                   project_dir=proj, model="m", prompt="go")
    await asyncio.wait_for(started.wait(), 3)

    task = asyncio.create_task(mgr.clear("omt_1"))
    await asyncio.sleep(0.05)
    assert agent.resets == [], "clear reset the agent mid-turn"
    assert agent.interrupted is False, "clear interrupted the running turn"

    release.set()
    assert await asyncio.wait_for(task, 3) is True
    assert agent.resets == [(proj, "m", "")]
    await asyncio.gather(*list(mgr._tasks))
  asyncio.run(_run())


def test_clear_on_a_branch_closed_while_it_waited_is_a_no_op(tmp_path):
  """close() marks the session closing before taking the lock, so a clear
  queued behind a turn must notice the agent was stopped instead of
  reconnecting a client its owner already tore down."""
  async def _run():
    started = asyncio.Event()
    release = asyncio.Event()

    class _Blocking(_FakeForkAgent):
      def __init__(self):
        self.resets = []
        self.stopped = False

      async def run_turn(self, prompt, on_event):
        started.set()
        await release.wait()
        return 0.0, {}

      async def bind_reply_anchor(self, _anchor):
        pass

      async def interrupt(self):
        release.set()

      async def stop(self):
        self.stopped = True

      async def reset(self, project_dir, model, resume=""):
        self.resets.append((project_dir, model, resume))

    agent = _Blocking()

    class _Main:
      def supports_fork(self):
        return True

      def full_access_refusal(self):
        return ""

      async def fork(self, *_a, **_kw):
        return agent

    mgr = _mgr(_ThreadChannel(), [], tmp_path)
    await mgr.open(isolated=False, main_agent=_Main(), anchor_msg_id="om_f", parent_sid="p",
                   project_dir=_proj(tmp_path), model="m", prompt="go")
    await asyncio.wait_for(started.wait(), 3)

    task = asyncio.create_task(mgr.clear("omt_1"))
    await asyncio.sleep(0.05)          # clear is queued behind the turn
    assert await mgr.close("omt_1") is True
    release.set()
    assert await asyncio.wait_for(task, 3) is False
    assert agent.resets == [], "clear reset an agent its branch had closed"
  asyncio.run(_run())


def test_a_closed_fork_does_not_block_a_daemon_ending_command(tmp_path):
  """A fork waiting on its Merge/Discard card holds no model process.

  `/restart`, `/exit`, `/dissolve` and `/upgrade` refuse while a branch is
  live because the branch's conversation cannot survive them. A CLOSED fork
  has nothing left to tear down — its agent is stopped and its decision card
  is stateless — so counting it as live refused those commands FOREVER after
  a `/fork close`: the refusal pointed at `/fork close`, which only re-posts
  the card.
  """
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)

  # The session is still registered — the decision card needs it.
  assert mgr.get("omt_1") is not None
  # …but it is not an open branch. The handlers gate the refusal on
  # `if live:` (agent.py), so an empty label list is what lets `/exit` run.
  assert mgr.count() == 0
  assert mgr.branch_labels() == []


def test_control_counting_a_closed_fork_blocks_exit_forever(tmp_path):
  """Permanent control: the old live-count included closing forks."""
  from nemo import commands
  ch, mgr, project, branch, card_id = _closed_fork_with_changes(tmp_path)
  with mock.patch.object(ForkManager, "_live_sessions",
                         lambda self: list(self._forks.values())):
    assert mgr.count() == 1
    assert mgr.branch_labels() == [branch]
    assert branch in commands.fork_guard_text("/exit", mgr.branch_labels())


def test_a_closing_fork_does_not_count_against_the_cap(tmp_path):
  """A pending decision must not eat a branch slot.

  With `max_forks=1`, an open fork is closed (deferred: waiting on its
  Merge/Discard card), then a new `/fork` opens fine. The closing fork's
  worktree is still on disk, but it holds no agent, so it is not an open
  branch.
  """
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path, max_forks=1)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_a",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    with open(os.path.join(main.workspaces[0].path, "app.py"), "w",
              encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    assert await mgr.close("omt_1") is True
    assert mgr.count() == 0          # nothing live; card pending
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_b",
                   parent_sid="p", project_dir=project, model="m",
                   prompt="second")
    assert len(main.fork_agents) == 2, "a pending decision must free the slot"
    assert not any("Too many open branches" in n for n in notes)
    assert mgr.count() == 1
  asyncio.run(_run())


def test_control_charging_the_pending_decision_starves_the_cap(tmp_path):
  """Permanent control: the old cap counted the closing fork."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    notes = []
    mgr = _mgr(ch, notes, tmp_path, max_forks=1)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_a",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    with open(os.path.join(main.workspaces[0].path, "app.py"), "w",
              encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    assert await mgr.close("omt_1") is True
    with mock.patch.object(ForkManager, "_live_sessions",
                           lambda self: list(self._forks.values())):
      await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_b",
                     parent_sid="p", project_dir=project, model="m",
                     prompt="second")
    assert len(main.fork_agents) == 1, "the stale count refuses a free slot"
    assert any("Too many open branches" in n for n in notes)
  asyncio.run(_run())


def test_a_commit_failure_keeps_the_fork_retryable(tmp_path):
  """A failed commit must not lose the worktree OR the retry path.

  The worktree is the only copy of the work, so the session stays registered
  (no buttons: there is nothing to decide yet) and a repeated `/fork close`
  retries the commit. Before, the failure path popped the session and the
  user could not reach the workspace again from the thread.
  """
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    spec = main.workspaces[0]
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    with mock.patch.object(
        fork_workspace.ForkWorkspace, "commit",
        side_effect=fork_workspace.ForkWorkspaceError(
          "git commit failed: disk on fire")):
      assert await mgr.close("omt_1") is True
    sess = mgr.get("omt_1")
    assert sess is not None, "the worktree is the only copy of the work"
    assert sess.closing is True
    note = str(ch.thread_cards[-1][1])
    assert "Fork close failed" in note
    assert spec.path in note
    assert _card_buttons(ch.thread_cards[-1][1]) == []
    assert os.path.isdir(spec.path)
    # A repeated close retries the (now working) commit and offers the card.
    assert await mgr.close("omt_1") is True
    buttons = _card_buttons(ch.thread_cards[-1][1])
    assert buttons, "the retried close must offer the decision"
    assert "Fork awaiting merge or discard" in str(ch.thread_cards[-1][1])
  asyncio.run(_run())


def test_control_a_commit_failure_that_drops_the_session_loses_the_retry(
    tmp_path):
  """Permanent control: the pre-fix close popped the session at entry, so a
  failed commit left the worktree unreachable from the thread — the exact
  dead end the kept session exists to prevent."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    spec = main.workspaces[0]
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    real_close = ForkManager.close

    async def pop_always(self, thread_id):
      ok = await real_close(self, thread_id)
      self._forks.pop(thread_id, None)   # the old "close is final" outcome
      return ok

    with mock.patch.object(fork_workspace.ForkWorkspace, "commit",
                           side_effect=RuntimeError("disk on fire")), \
         mock.patch.object(ForkManager, "close", pop_always):
      assert await mgr.close("omt_1") is True
    assert mgr.get("omt_1") is None
    assert _card_buttons(ch.thread_cards[-1][1]) == []
    # The retry can no longer find the fork: the work only exists on disk.
    assert await mgr.close("omt_1") is False
  asyncio.run(_run())


def test_close_of_a_fork_whose_worktree_vanished_ends_cleanly(tmp_path):
  """A checkout removed outside Nemo must not make `/fork close` fail forever.

  2026-12-22, oc_1869659d…: the main chat cleaned up a fork it believed stale
  (`git worktree remove` + `git branch -D`) on 12-20; the live session stayed
  in memory, and its `/fork close` two days later died on `git add` and kept
  the session retryable for a directory that could never come back. A gone
  worktree is nothing left to commit, not a commit failure.
  """
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    sess = mgr.get("omt_1")
    spec = main.workspaces[0]
    branch = sess.workspace.branch
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    # Outside Nemo: the main chat removes the stale worktree AND branch.
    subprocess.run(
      ["git", "-C", project, "worktree", "remove", "--force", spec.path],
      check=True, capture_output=True)
    subprocess.run(
      ["git", "-C", project, "branch", "-D", branch],
      check=True, capture_output=True)
    if sess.workspace.meta_path:
      try:
        os.remove(sess.workspace.meta_path)
      except FileNotFoundError:
        pass

    assert await mgr.close("omt_1") is True
    assert mgr.get("omt_1") is None, "the gone fork must not stay retryable"
    note = str(ch.thread_cards[-1][1])
    assert "no longer exists" in note
    assert "Fork close failed" not in note
    assert _card_buttons(ch.thread_cards[-1][1]) == [], \
      "a branch that does not exist has nothing to merge or drop"
  asyncio.run(_run())


def test_close_of_a_fork_whose_worktree_vanished_keeps_the_branch(tmp_path):
  """Only the checkout vanished: the branch's commits must still be reported,
  the session ends (nothing left to retry on disk), and the Merge/Discard
  buttons still work off the branch."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    sess = mgr.get("omt_1")
    spec = main.workspaces[0]
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    subprocess.run(
      ["git", "-C", spec.path, "-c", "user.name=t", "-c", "user.email=t@t",
       "commit", "-qam", "fork work"], check=True, capture_output=True)
    subprocess.run(
      ["git", "-C", project, "worktree", "remove", "--force", spec.path],
      check=True, capture_output=True)

    assert await mgr.close("omt_1") is True
    assert mgr.get("omt_1") is None
    card = ch.thread_cards[-1][1]
    note = str(card)
    assert "app.py" in note, "the branch's changes must still be listed"
    assert "worktree had already been removed" in note
    assert "Fork close failed" not in note
    assert len(_card_buttons(card)) == 2, "the branch still gets Merge/Discard"
  asyncio.run(_run())


def test_control_without_the_vanished_worktree_check_close_stays_stuck(tmp_path):
  """Permanent control: with `worktree_exists` patched to claim the checkout
  is there, the old code path runs (`git add` on the missing dir -> commit
  failure) and the session stays registered as a retryable dead end."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    sess = mgr.get("omt_1")
    spec = main.workspaces[0]
    branch = sess.workspace.branch
    subprocess.run(
      ["git", "-C", project, "worktree", "remove", "--force", spec.path],
      check=True, capture_output=True)
    subprocess.run(
      ["git", "-C", project, "branch", "-D", branch],
      check=True, capture_output=True)
    with mock.patch.object(
        fork_workspace.ForkWorkspace, "worktree_exists",
        lambda self: True):
      assert await mgr.close("omt_1") is True
    assert mgr.get("omt_1") is not None, "the pre-fix path keeps it stuck"
    assert "Fork close failed" in str(ch.thread_cards[-1][1])
    assert _card_buttons(ch.thread_cards[-1][1]) == []
  asyncio.run(_run())


def test_a_token_naming_a_live_forks_branch_is_refused(tmp_path):
  """A decision token must not reach a fork that is still running.

  The branch name is printed on the card and the token is attacker-supplied,
  so a crafted `fork_drop` (or merge) naming a LIVE fork's branch used to
  reclaim that fork's worktree and pop its session, orphaning the agent. A
  live fork is only ever ended by `/fork close`.
  """
  from nemo.fork import encode_branch_action

  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    sess = mgr.get("omt_1")
    branch = sess.workspace.branch
    worktree = sess.workspace.path

    for kind in ("fork_drop", "fork_merge"):
      action = encode_branch_action(kind, project, branch, "main")
      assert await mgr.branch_action(action, "om_card") is True

    # Nothing changed: session, worktree, branch and agent all survive.
    assert mgr.get("omt_1") is sess
    assert sess.closing is False
    assert os.path.isdir(worktree)
    assert main.fork_agents[0].stopped is False
    assert subprocess.run(
      ["git", "-C", project, "rev-parse", "--verify", branch],
      capture_output=True).returncode == 0
    assert "still live" in str(ch.thread_cards[-1][1])
  asyncio.run(_run())


def test_control_without_the_live_guard_a_token_reclaims_a_live_fork(tmp_path):
  """Permanent control: the old lookup matched on the branch name alone.

  Pins the damage that matching is there to prevent — the live session is
  popped and its worktree removed while its agent is still running.
  """
  from nemo.fork import encode_branch_action

  def _branch_only(self, project, branch):
    for s in self._forks.values():
      if s.workspace is not None and s.workspace.branch == branch:
        return s
    return None

  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    sess = mgr.get("omt_1")
    branch = sess.workspace.branch
    worktree = sess.workspace.path
    with mock.patch.object(ForkManager, "_live_session_for_branch",
                           return_value=None), \
         mock.patch.object(ForkManager, "_session_for_branch",
                           _branch_only):
      await mgr.branch_action(
        encode_branch_action("fork_drop", project, branch, ""), "om_card")
    assert mgr.get("omt_1") is None, "the live session was popped"
    assert not os.path.isdir(worktree), "its worktree was removed under it"
  asyncio.run(_run())


def test_a_deferred_card_with_an_unreadable_diff_still_explains_the_worktree(
    tmp_path):
  """The committed-but-no-file-list shape must still say where the worktree
  is and that the decision is what releases it.

  This shape used to return BEFORE the deferred sentence, so the buttons
  appeared with no explanation of the pending worktree.
  """
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    project = _proj(tmp_path)
    await mgr.open(isolated=False, main_agent=main, anchor_msg_id="om_f",
                   parent_sid="p", project_dir=project, model="m", prompt="go")
    await asyncio.gather(*list(mgr._tasks))
    spec = main.workspaces[0]
    with open(os.path.join(spec.path, "app.py"), "w", encoding="utf-8") as f:
      f.write("print('changed by fork')\n")
    with mock.patch.object(fork_workspace.ForkWorkspace, "changed_files",
                           return_value=[]):
      assert await mgr.close("omt_1") is True
    note = str(ch.thread_cards[-1][1])
    assert "Work is saved" in note
    assert "until you merge or discard" in note
    assert spec.path in note
    assert _card_buttons(ch.thread_cards[-1][1]), "the decision is still offered"
    assert mgr.get("omt_1") is not None
    # Control: the shape WITHOUT the deferred flag (the pre-fix return) has no
    # worktree/retry sentence at all — that is what the flag adds.
    plain = ForkManager._close_card_text(mgr.get("omt_1").workspace,
                                         [], "", True)
    assert "until you merge or discard" not in plain
  asyncio.run(_run())


# --------------------------------------------------------------------------
# /forks — the listing
# --------------------------------------------------------------------------

def _listed_session(thread_id: str, *, fork_id: str, branch: str,
                    closing: bool = False, writable: bool = True,
                    isolated: bool = False, prompt0: str = "go",
                    project: str = "/proj"):
  """A registered session with a real workspace shape (no subprocess)."""
  from nemo.fork import ForkSession
  from nemo.fork_workspace import ForkWorkspace

  ws = ForkWorkspace(
    path=f"/forks/{fork_id}", project=project, branch=branch,
    worktree_top=f"/forks/{fork_id}", base="e84add2aacf065396e",
    meta_path=f"/forks/{fork_id}.json")
  return ForkSession(
    agent=mock.Mock(), root_msg_id="om_root", thread_id=thread_id,
    chat_id="oc_test", prompt0=prompt0, fork_id=fork_id, workspace=ws,
    anchor_msg_id=f"om_anchor_{thread_id}",
    writable=writable, isolated=isolated, closing=closing)


def _listing_run(tmp_path, sessions, fn):
  """`fn(mgr)` against a manager holding `sessions` (it needs a live loop)."""
  async def _run():
    mgr = _mgr(_ThreadChannel(), [], tmp_path)
    for sess in sessions:
      mgr._forks[sess.thread_id] = sess
    return fn(mgr)
  return asyncio.run(_run())


def test_the_forks_listing_names_each_branch_and_where_it_came_from(tmp_path):
  """/forks rows are compact and high-signal: branch + state, origin
  (base commit + open time; project only across projects), and the prompt
  that started it.

  No applink: `client/thread/open` is dead and `client/chat/open` is a silent
  no-op from inside the chat rendering the card (measured 2026-12-21), so a
  link here only invited useless taps. The `▶ n` buttons are the way in.
  """
  from nemo.fork import fork_listing_markdown

  live = _listed_session(
    "omt_live", fork_id="20261220-230622-837b2d",
    branch="nemo/fork-20261220-230622-837b2d",
    prompt0="review\n  the   auth flow")
  done = _listed_session(
    "omt_done", fork_id="20261219-091500-abcdef",
    branch="nemo/fork-20261219-091500-abcdef", closing=True)

  def check(mgr):
    return fork_listing_markdown(mgr.listing())

  text = _listing_run(tmp_path, [live, done], check)

  assert "applink" not in text
  assert "nemo/fork-20261220-230622-837b2d" in text
  # The state the rest of the chat cannot see at all.
  assert "closed, awaiting Merge/Discard" in text
  # Origin on a SINGLE-project chat: base commit + open time, and NO project
  # path — both rows share the chat's one project, so repeating it on every
  # line is noise.
  assert "base e84add2 · opened 12-20 23:06" in text
  assert "base e84add2 · opened 12-19 09:15" in text
  assert "from `/proj`" not in text
  # A multi-line prompt collapses to one line; the grey note stays single.
  assert "review the auth flow" in text
  for line in text.splitlines():
    assert line.count("<font") == line.count("</font>"), line


def test_the_listing_shows_from_only_when_branches_span_projects(tmp_path):
  """`from` is the one thing that tells rows from DIFFERENT projects apart.

  A chat can `/cd` and fork from another project, and dormant branches keep
  their own project across restarts — so a listing that spans several
  projects names each row's project; a single-project listing drops it.
  """
  from nemo.fork import fork_listing_markdown

  a = _listed_session(
    "omt_a", fork_id="20261220-230622-837b2d",
    branch="nemo/fork-20261220-230622-837b2d", project="/proj-a")
  b = _listed_session(
    "omt_b", fork_id="20261219-091500-abcdef",
    branch="nemo/fork-20261219-091500-abcdef", project="/proj-b")

  def check(mgr):
    return fork_listing_markdown(mgr.listing())

  text = _listing_run(tmp_path, [a, b], check)
  assert "from `/proj-a` @ e84add2 · opened 12-20 23:06" in text
  assert "from `/proj-b` @ e84add2 · opened 12-19 09:15" in text


def test_the_listing_collapses_the_home_directory_in_origin(tmp_path):
  from nemo import fork

  home = os.path.expanduser("~")
  assert fork._short_path(home) == "~"
  assert fork._short_path(home + "/code/app") == "~/code/app"
  assert fork._short_path("/proj") == "/proj"


def test_the_listing_separates_forks_from_consults(tmp_path):
  """The two kinds are SECTIONS: they differ in what they do to the project
  and how they end, so one interleaved list made a consult look like a fork
  someone had forgotten to close."""
  from nemo.fork import fork_listing_markdown

  fork = _listed_session("omt_fork", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d",
                         prompt0="refactor the loader")
  consult = _listed_session("omt_consult", fork_id="20261220-101112-999999",
                            branch="", writable=False,
                            prompt0="what does the retry layer do")
  consult.workspace = None          # a /consult has no worktree at all

  def check(mgr):
    return fork_listing_markdown(mgr.listing())

  text = _listing_run(tmp_path, [consult, fork], check)

  forks_at, consults_at = text.index("**Forks (1)**"), text.index("**Consults (1)**")
  assert forks_at < consults_at, "forks lead; a chat's own branches first"
  # Each section states what the kind MEANS, not just how many.
  assert "git worktree" in text
  assert "no branch to merge" in text
  # A consult has no branch to name it by — its prompt is the identity.
  assert "what does the retry layer do" in text
  assert "`20261220-101112-999999`" not in text
  # The fork carries its origin (base + open time on a one-project chat); a
  # consult has no workspace, so its origin is the open time alone.
  assert "base e84add2 · opened 12-20 23:06" in text
  assert "opened 12-20 10:11" in text


def test_a_kind_with_no_branches_gets_no_header(tmp_path):
  """An empty section is noise: a chat that only ever runs /consult must not
  be told it has zero forks."""
  from nemo.fork import fork_listing_markdown

  consult = _listed_session("omt_consult", fork_id="20261220-101112-999999",
                            branch="", writable=False, prompt0="review this")
  consult.workspace = None

  text = _listing_run(tmp_path, [consult],
                      lambda mgr: fork_listing_markdown(mgr.listing()))

  assert "**Consults (1)**" in text
  assert "Forks" not in text


def test_the_listing_shows_a_closing_branch_the_guards_hide(tmp_path):
  """A closed branch is invisible to count()/branch_labels() (the daemon-ending
  guards must not see it) yet still holds a worktree awaiting a decision."""
  from nemo.fork import fork_listing_markdown

  done = _listed_session("omt_done", fork_id="20261219-091500-abcdef",
                         branch="nemo/fork-20261219-091500-abcdef",
                         closing=True)

  def check(mgr):
    assert mgr.count() == 0
    assert mgr.branch_labels() == []
    assert len(mgr.listing()) == 1
    return fork_listing_markdown(mgr.listing())

  assert "awaiting Merge/Discard" in _listing_run(tmp_path, [done], check)


def test_an_empty_listing_says_how_to_open_one(tmp_path):
  from nemo.fork import fork_listing_markdown

  text = _listing_run(
    tmp_path, [], lambda mgr: fork_listing_markdown(mgr.listing()))

  assert "No open branches" in text
  assert "/fork <prompt>" in text and "/consult <prompt>" in text


def test_a_mention_is_only_emitted_for_a_real_open_id():
  """The operator id comes off a relay payload, so it is shape-checked before
  it is spliced into `<at user_id="…">` markup."""
  from nemo import fork

  assert fork._mention_at("ou_abc123XYZ") == '<at user_id="ou_abc123XYZ"></at> '
  for bad in ("", "ou_", "om_123", 'ou_a"b', '<at user_id="ou_x"></at>',
              "ou_a<b>"):
    assert fork._mention_at(bad) == "", bad
  assert fork._thread_nudge("nemo/fork-x") == (
    "📍 `nemo/fork-x` — bumped from `/forks`.")


def test_control_without_the_closing_branch_the_pending_decision_has_no_entry(
  tmp_path,
):
  """Permanent control: filtering closing branches out of the listing (what
  count() does) hides the one state whose worktree nothing else reports."""
  from nemo.fork import ForkManager, fork_listing_markdown

  real_listing = ForkManager.listing
  done = _listed_session("omt_done", fork_id="20261219-091500-abcdef",
                         branch="nemo/fork-20261219-091500-abcdef",
                         closing=True)
  live = _listed_session("omt_live", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")

  def live_only(self):
    return [i for i in real_listing(self) if not i.closing]

  def check(mgr):
    with mock.patch.object(ForkManager, "listing", live_only):
      return fork_listing_markdown(mgr.listing())

  text = _listing_run(tmp_path, [done, live], check)
  assert "awaiting Merge/Discard" not in text
  assert "**Forks (1)**" in text


# --------------------------------------------------------------------------
# /forks — the "▶ n" button (the way IN, since the link is a no-op here)
# --------------------------------------------------------------------------

def _columns(card) -> list:
  """Every column_set column in a card body, in order."""
  out = []
  for el in card.get("body", {}).get("elements", []):
    if el.get("tag") == "column_set":
      out.extend(el.get("columns", []))
  return out


def _with_manager(tmp_path, sessions, fn):
  """``fn(mgr)`` for a manager holding `sessions` (it needs a live loop)."""
  async def _run():
    mgr = _mgr(_ThreadChannel(), [], tmp_path)
    for sess in sessions:
      mgr._forks[sess.thread_id] = sess
    return await fn(mgr) if inspect.iscoroutinefunction(fn) else fn(mgr)
  return asyncio.run(_run())


def _listing_card(tmp_path, sessions, chat_id="oc_test"):
  """The `/forks` card for `sessions`."""
  from nemo.fork import build_listing_card

  return _with_manager(
    tmp_path, sessions,
    lambda mgr: build_listing_card(mgr.listing(), chat_id=chat_id))


def _listed_consult(thread_id: str, *, fork_id: str, prompt0: str):
  sess = _listed_session(thread_id, fork_id=fork_id, branch="",
                         writable=False, prompt0=prompt0)
  sess.workspace = None              # a /consult has no worktree at all
  return sess


def test_a_forks_entry_carries_a_button_that_names_its_own_thread(tmp_path):
  """The button IS the entry point: the applink cannot navigate from inside the
  chat that renders it, so a listing of links alone is readable but untappable.

  The caption is a NUMBER plus a clipped name — Lark clips a button to one
  line, and the number is what ties it back to its row in the body.
  """
  from nemo.fork import build_listing_card, decode_thread_action

  live = _listed_session("omt_live", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  consult = _listed_consult("omt_consult", fork_id="20261220-101112-999999",
                            prompt0="what does the retry layer do")

  card = _listing_card(tmp_path, [live, consult])

  buttons = _card_buttons(card)
  assert len(buttons) == 2, buttons
  # Forks lead the body, so they lead the buttons too — and the numbering the
  # body shows is GLOBAL, which is exactly why a consult is "2." here.
  # The caption is the SAME timestamp the body's "opened …" cue shows: every
  # writable branch is named ``nemo/fork-<id>``, so clipping the full name kept
  # the shared prefix and lost the only part that differs.
  assert buttons[0][0] == "▶ 1 · 12-20 23:06", buttons[0][0]
  assert buttons[1][0] == "▶ 2 · 12-20 10:11", buttons[1][0]
  assert all(a.startswith("fork_open:") for _c, a in buttons)
  # The token carries the branch's identity, because the click arrives with
  # NOTHING else: the label names it and the root message is where a reply
  # lands inside its thread.
  assert decode_thread_action(buttons[0][1]) == (
    "nemo/fork-20261220-230622-837b2d", "om_root", "omt_live")
  assert decode_thread_action(buttons[1][1])[2] == "omt_consult"
  # Every button's chat id rides along, or the relay cannot route the action.
  for col in _columns(card):
    for btn in col["elements"]:
      assert btn["value"]["chat_id"] == "oc_test"


def test_the_button_number_is_the_number_the_body_shows(tmp_path):
  """A button whose number does not appear in the body points at nothing.

  Per-section numbering (1..n forks, then 1..m consults) gave two rows the
  number ``1.`` in one card; the buttons are numbered from the SAME grouping,
  so they cannot disagree.
  """
  from nemo.fork import fork_listing_markdown

  fork = _listed_session("omt_fork", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  consult = _listed_consult("omt_consult", fork_id="20261220-101112-999999",
                            prompt0="review this")

  card = _listing_card(tmp_path, [consult, fork])
  body = _with_manager(
    tmp_path, [consult, fork],
    lambda mgr: fork_listing_markdown(mgr.listing()))
  numbers_in_body = re.findall(r"\*\*(\d+)\.\*\*", body)
  assert numbers_in_body == ["1", "2"], numbers_in_body
  button_numbers = [
    caption.split(" · ")[0].removeprefix("▶ ")
    for caption, _ in _card_buttons(card)]
  assert button_numbers == numbers_in_body
  # And the numbering is by KIND, not by registration order: the fork is the
  # second session registered here and is still row 1.
  assert "**Forks (1)**" in body


def _thread_action_run(tmp_path, action, sessions, card_msg_id="om_listing",
                       operator_open_id=""):
  """Tap `action` on a `/forks` card; returns (channel, ok)."""
  ch = _ThreadChannel()

  async def _run():
    mgr = _mgr(ch, [], tmp_path)
    for sess in sessions:
      mgr._forks[sess.thread_id] = sess
    return await mgr.thread_action(
      action, card_msg_id, operator_open_id=operator_open_id)

  return ch, asyncio.run(_run())


def test_the_thread_nudge_mentions_who_clicked(tmp_path):
  """The clicker is @mentioned in the nudge, so Lark surfaces an unread cue on
  the thread in the group — the thread is findable without opening it."""
  live = _listed_session("omt_live", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  action = _card_buttons(_listing_card(tmp_path, [live]))[0][1]

  ch, ok = _thread_action_run(
    tmp_path, action, [live], operator_open_id="ou_clicker01")

  assert ok is True
  anchor, text = ch.thread_texts[0]
  assert anchor == "om_root"
  assert text.startswith('<at user_id="ou_clicker01"></at> '), text
  assert "nemo/fork-20261220-230622-837b2d" in text


def test_control_without_the_mention_the_clicker_gets_no_unread_cue(tmp_path):
  """Permanent control: with the mention stripped (what the nudge posted
  before), the bump still lands but nothing cues the clicker in the group."""
  from nemo import fork as fork_mod

  live = _listed_session("omt_live", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  action = _card_buttons(_listing_card(tmp_path, [live]))[0][1]

  with mock.patch.object(fork_mod, "_mention_at", lambda _id: ""):
    ch, ok = _thread_action_run(
      tmp_path, action, [live], operator_open_id="ou_clicker01")

  assert ok is True
  _, text = ch.thread_texts[0]
  assert "<at " not in text


def test_a_thread_button_bumps_that_branchs_thread(tmp_path):
  """The click posts ONE line into the branch's own thread.

  That is the whole mechanism: the thread's reply count in the group is then a
  native tap target, which is the entry point no applink provides.
  """
  from nemo.fork import encode_thread_action

  live = _listed_session("omt_live", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  action = _card_buttons(_listing_card(tmp_path, [live]))[0][1]
  assert action == encode_thread_action(
    "nemo/fork-20261220-230622-837b2d", "om_root", "omt_live")

  ch, ok = _thread_action_run(tmp_path, action, [live])

  assert ok is True
  assert len(ch.thread_texts) == 1, ch.thread_texts
  anchor, text = ch.thread_texts[0]
  # Anchored at the thread's ROOT card, so the reply lands in that thread and
  # not at the chat root.
  assert anchor == "om_root"
  # The nudge names the branch: read from inside the thread, the user must
  # still know which one they landed in.
  assert "nemo/fork-20261220-230622-837b2d" in text
  # Nothing replaced the listing and no error card was posted.
  assert ch.updates == []
  assert ch.thread_cards == []


def test_a_button_that_names_an_unknown_thread_still_says_something(tmp_path):
  """An undecodable token is our button from an older build: the click must
  not vanish, or the user taps and the card does nothing at all."""
  from nemo.fork import FORK_OPEN_PREFIX

  ch, ok = _thread_action_run(
    tmp_path, f"{FORK_OPEN_PREFIX}not-base64!!", [])

  assert ok is True
  assert ch.thread_texts == []
  assert len(ch.thread_cards) == 1
  assert "expired" in str(ch.thread_cards[0][1]).lower()


def test_a_thread_action_is_not_ours_when_the_prefix_is_not_ours(tmp_path):
  """``thread_action`` must decline a merge/discard token rather than swallow
  it, or the two button families silently shadow each other."""
  from nemo.fork import encode_branch_action

  action = encode_branch_action("fork_drop", "/proj", "nemo/fork-x", "")
  ch, ok = _thread_action_run(tmp_path, action, [])

  assert ok is False
  assert ch.thread_cards == [] and ch.thread_texts == []


def test_control_without_the_button_a_tap_on_the_listing_changes_nothing(tmp_path):
  """Permanent control: the dispatch branch that answers ``fork_open:``.

  Without it the relay's card action is unhandled, so tapping ``▶ 1`` posts
  nothing and the thread is never bumped — the listing stays readable and
  untappable, which is exactly the state before this existed.
  """
  live = _listed_session("omt_live", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  action = _card_buttons(_listing_card(tmp_path, [live]))[0][1]

  async def _run():
    ch = _ThreadChannel()
    mgr = _mgr(ch, [], tmp_path)
    mgr._forks[live.thread_id] = live
    with mock.patch.object(ForkManager, "thread_action",
                           lambda self, a, mid="": asyncio.sleep(
                             0, result=False)):
      assert await mgr.thread_action(action, "om_listing") is False
    return ch

  ch = asyncio.run(_run())
  assert ch.thread_texts == [], "no bump, so no cue in the group"


def test_control_per_section_numbering_puts_two_rows_on_one_number(tmp_path):
  """Permanent control: numbering each section from 1 (what the body used to
  do) hands two different buttons the same caption prefix, so the number —
  the ONLY thing tying a clipped button to its row — stops identifying."""
  from nemo import fork as fork_mod

  fork = _listed_session("omt_fork", fork_id="20261220-230622-837b2d",
                         branch="nemo/fork-20261220-230622-837b2d")
  consult = _listed_consult("omt_consult", fork_id="20261220-101112-999999",
                            prompt0="review this")

  def per_section(infos):
    forks, consults = fork_mod._grouped(infos)
    return ([(n, i) for n, i in enumerate(forks, 1)]
            + [(n, i) for n, i in enumerate(consults, 1)])

  async def _run():
    mgr = _mgr(_ThreadChannel(), [], tmp_path)
    for sess in (fork, consult):
      mgr._forks[sess.thread_id] = sess
    with mock.patch.object(fork_mod, "_numbered", per_section):
      card = fork_mod.build_listing_card(mgr.listing(), chat_id="oc_test")
      body = fork_mod.fork_listing_markdown(mgr.listing())
    return card, body

  card, body = asyncio.run(_run())
  captions = [c for c, _ in _card_buttons(card)]
  assert captions[0].startswith("▶ 1 · ") and captions[1].startswith("▶ 1 · "), \
    captions
  assert re.findall(r"\*\*(\d+)\.\*\*", body) == ["1", "1"]


async def _open_worked_fork(ch, tmp_path, *, prompt="add the retry",
                            anchor="om_f"):
  """Open one real `/fork`, give its worktree a file, and return
  ``(manager, project, session)`` — the commit happens later (close/shutdown)."""
  mgr = _mgr(ch, [], tmp_path)
  proj = _proj(tmp_path)
  await mgr.open(isolated=False, main_agent=_FakeMainAgent(),
                 anchor_msg_id=anchor, parent_sid="p",
                 project_dir=proj, model="m", prompt=prompt)
  await asyncio.gather(*list(mgr._tasks))
  sess = mgr.get("omt_1")
  assert sess is not None, mgr._forks
  with open(os.path.join(sess.workspace.path, "retry.py"), "w",
            encoding="utf-8") as f:
    f.write("RETRIES = 3\n")
  return mgr, proj, sess


def _restarted_manager(tmp_path):
  """A fresh manager over the SAME fork root, as a new daemon process sees it.

  `fork_workspace.sweep` runs once per process, so the root is un-marked first
  — otherwise the restart's startup sweep (which reclaims the old worktree)
  would be skipped and the test would not exercise the real restart path.
  """
  fork_workspace._swept_roots.discard(str(tmp_path / "forks"))
  ch = _ThreadChannel()
  return _mgr(ch, [], tmp_path), ch


def test_a_branch_outlives_a_daemon_restart_in_the_forks_listing(tmp_path):
  """A `/fork` left open when the daemon restarted vanished from `/forks`
  even though its work had been committed to its git branch (the startup
  sweep reclaims the worktree; the branch survives). The listing now names
  that branch — dormant, with the git commands that finish it — and its
  `▶` button still jumps to the old thread.
  """
  from nemo.fork import (
    build_listing_card, decode_thread_action, fork_listing_markdown,
  )

  async def _run():
    mgr, project, sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    branch, root_id = sess.workspace.branch, sess.root_msg_id
    worktree = sess.workspace.path
    await mgr.shutdown()            # commits the branch, like a restart does
    mgr2, _ch2 = _restarted_manager(tmp_path)
    infos = mgr2.listing()
    return (infos, fork_listing_markdown(infos),
            build_listing_card(infos, chat_id="oc_test"),
            branch, root_id, worktree, project)

  infos, text, card, branch, root_id, worktree, project = asyncio.run(_run())

  assert len(infos) == 1, infos
  info = infos[0]
  assert info.dormant is True
  assert info.branch == branch
  assert info.thread_id == "omt_1"
  assert info.root_msg_id == root_id
  assert info.project == project
  assert info.worktree == ""
  assert not os.path.exists(worktree), \
    "the restart's startup sweep must reclaim the old worktree"
  assert branch in text
  assert "committed — session ended" in text
  assert f"git merge --no-ff {branch}" in text
  assert f"git branch -D {branch}" in text
  assert "daemon restart" in text
  for line in text.splitlines():
    assert line.count("<font") == line.count("</font>"), line
  buttons = _card_buttons(card)
  assert len(buttons) == 1 and buttons[0][0].startswith("▶ 1 · "), buttons
  assert decode_thread_action(buttons[0][1]) == (branch, root_id, "omt_1")


def test_a_restarted_branchs_thread_gets_a_notice_instead_of_silence(tmp_path):
  """A message in a restarted branch's Lark thread must stay in that thread:
  its model session is gone, and letting it fall through to the MAIN chat
  would answer it with no context from the branch."""
  async def _run():
    mgr, _project, sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    branch = sess.workspace.branch
    await mgr.shutdown()
    mgr2, ch2 = _restarted_manager(tmp_path)
    info = mgr2.dormant_branch("omt_1")
    assert mgr2.dormant_branch("omt_other") is None
    assert info is not None
    await mgr2.notice_dormant(info)
    return info, branch, ch2.thread_cards

  info, branch, sent = asyncio.run(_run())
  assert info.branch == branch
  assert len(sent) == 1, sent
  anchor, card = sent[0]
  assert anchor == info.root_msg_id
  body = str(card)
  assert branch in body
  assert "git merge --no-ff" in body and "git branch -D" in body
  assert "restarted" in body


def test_a_merged_branch_leaves_the_restarted_listing(tmp_path):
  """A click on the Merge button of a branch whose daemon is gone lands the
  work AND forgets the branch, so `/forks` stops offering it (git keeps the
  ref — the card says how to delete it)."""
  from nemo import fork as fork_mod
  from nemo.fork import encode_branch_action

  async def _run():
    mgr, project, sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    branch = sess.workspace.branch
    await mgr.shutdown()
    mgr2, _ch2 = _restarted_manager(tmp_path)
    assert len(mgr2.listing()) == 1
    target = fork_workspace.head_target(project)
    action = encode_branch_action("fork_merge", project, branch, target)
    ok = await mgr2.branch_action(action, "")
    return (ok, mgr2.listing(),
            fork_mod._load_registry(str(tmp_path / "forks")),
            project, branch)

  ok, listing, rows, project, branch = asyncio.run(_run())
  assert ok is True
  assert listing == []
  assert rows == []
  assert fork_workspace.branch_exists(project, branch)
  with open(os.path.join(project, "retry.py"), encoding="utf-8") as f:
    assert f.read() == "RETRIES = 3\n"


def test_a_dropped_branch_leaves_the_listing_and_its_registry(tmp_path):
  from nemo import fork as fork_mod
  from nemo.fork import encode_branch_action

  async def _run():
    mgr, project, sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    branch = sess.workspace.branch
    await mgr.close("omt_1")          # commits; waits on its decision card
    assert fork_mod._load_registry(str(tmp_path / "forks")), \
      "a branch waiting on Merge/Discard is still listed"
    action = encode_branch_action("fork_drop", project, branch, "")
    ok = await mgr.branch_action(action, "")
    return (ok, mgr.listing(),
            fork_mod._load_registry(str(tmp_path / "forks")),
            project, branch)

  ok, listing, rows, project, branch = asyncio.run(_run())
  assert ok is True
  assert listing == []
  assert rows == []
  assert not fork_workspace.branch_exists(project, branch)


def test_the_listing_prunes_a_registry_row_whose_branch_is_gone(tmp_path):
  async def _run():
    from nemo import fork as fork_mod

    mgr, project, sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    branch = sess.workspace.branch
    await mgr.shutdown()
    mgr2, _ch2 = _restarted_manager(tmp_path)
    # The startup sweep reclaimed the worktree, so git can delete the branch.
    subprocess.run(["git", "-C", project, "branch", "-D", branch], check=True,
                   capture_output=True)
    return mgr2.listing(), fork_mod._load_registry(str(tmp_path / "forks"))

  listing, rows = asyncio.run(_run())
  assert listing == []
  assert rows == []


def test_the_listing_prunes_a_branch_merged_by_hand(tmp_path):
  """Merging a branch with git leaves the ref behind; the decision is done,
  so the listing must not keep offering it."""
  async def _run():
    mgr, project, sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    branch = sess.workspace.branch
    await mgr.shutdown()
    mgr2, _ch2 = _restarted_manager(tmp_path)
    subprocess.run(
      ["git", "-C", project, "-c", "user.name=t", "-c", "user.email=t@t",
       "merge", "--no-ff", "-q", "-m", "merge", branch],
      check=True, capture_output=True)
    return mgr2.listing(), fork_workspace.branch_exists(project, branch)

  listing, exists = asyncio.run(_run())
  assert exists is True, "git merge keeps the branch ref"
  assert listing == []


def test_control_without_the_registry_a_restarted_branch_is_invisible(tmp_path):
  """Permanent control: the pre-fix `/forks` read only in-memory sessions, so
  a branch a previous daemon left open disappeared from the listing. With the
  persisted-branch read patched out the restarted listing is empty again."""
  async def _run():
    mgr, _project, _sess = await _open_worked_fork(_ThreadChannel(), tmp_path)
    await mgr.shutdown()
    mgr2, _ch2 = _restarted_manager(tmp_path)
    with mock.patch.object(ForkManager, "_dormant_infos", return_value=[]):
      return mgr2.listing()

  assert asyncio.run(_run()) == []


def test_a_pre_registry_fork_branch_is_adopted_from_git(tmp_path):
  """A fork branch opened before the persisted registry existed has no record
  at all. `/forks` adopts it straight from git (and stops listing it once it
  is merged) — it has no known thread, so no ▶ button is offered for it."""
  from nemo.fork import build_listing_card, fork_listing_markdown

  project = _proj(tmp_path)
  base = subprocess.run(
    ["git", "-C", project, "rev-parse", "--abbrev-ref", "HEAD"],
    check=True, capture_output=True, text=True).stdout.strip()
  branch = "nemo/fork-20261220-093000-abc123"
  subprocess.run(["git", "-C", project, "checkout", "-q", "-b", branch],
                 check=True, capture_output=True)
  (tmp_path / "proj" / "old.py").write_text("x = 1\n", encoding="utf-8")
  subprocess.run(["git", "-C", project, "-c", "user.name=t", "-c",
                  "user.email=t@t", "add", "-A"], check=True, capture_output=True)
  subprocess.run(["git", "-C", project, "-c", "user.name=t", "-c",
                  "user.email=t@t", "commit", "-qm", "old fork work"],
                 check=True, capture_output=True)
  subprocess.run(["git", "-C", project, "checkout", "-q", base],
                 check=True, capture_output=True)

  async def _run():
    mgr = _mgr(_ThreadChannel(), [], tmp_path, project_dir=project)
    infos = mgr.listing()
    return (infos, fork_listing_markdown(infos),
            build_listing_card(infos, chat_id="oc_test"))

  infos, text, card = asyncio.run(_run())
  assert len(infos) == 1, infos
  info = infos[0]
  assert info.dormant is True
  assert info.branch == branch
  assert info.fork_id == "20261220-093000-abc123"
  assert info.thread_id == "" and info.root_msg_id == ""
  assert branch in text
  assert "committed — session ended" in text
  assert f"git merge --no-ff {branch}" in text
  assert f"git branch -D {branch}" in text
  assert "opened 12-20 09:30" in text
  assert _card_buttons(card) == [], "no thread to jump to"

  subprocess.run(
    ["git", "-C", project, "-c", "user.name=t", "-c", "user.email=t@t",
     "merge", "--no-ff", "-q", "-m", "merge", branch],
    check=True, capture_output=True)
  assert asyncio.run(_run())[0] == []


def _watch(thread_id="omt_1", *, status="completed", watch_id="w1",
           tail=("line one",)):
  from collections import deque

  from nemo.watches import Watch

  return Watch(
    watch_id=watch_id, description="build progress", command="echo hi",
    timeout_ms=0, chat_id="oc_test", started_at=0.0, status=status,
    tail=deque(tail), thread_id=thread_id, root_msg_id="om_t1",
    cwd="/tmp")


def test_a_default_fork_gets_a_scoped_watch_armer(tmp_path):
  """A default (full-access) branch inherits the main chat's Monitor channel:
  ForkManager.open installs an armer that pins each watch to THIS branch's
  thread, card anchor and worktree."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    armed: list[tuple[str, dict[str, object]]] = []

    async def host_arm(sess, tool_input):
      armed.append((sess.thread_id, tool_input))
      return True, "已接管 watch w1"

    mgr = _mgr(ch, [], tmp_path, arm_watch=host_arm)
    await mgr.open(isolated=False, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    agent = main.fork_agents[0]
    assert agent.watch_armer is not None
    assert agent.watch_host_loop is mgr._loop
    payload = {"command": "sleep 1", "description": "d", "timeout_ms": 0}
    ok, reason = await agent.watch_armer(payload)
    return ok, reason, armed, mgr

  ok, reason, armed, _mgr_inst = asyncio.run(_run())
  assert ok is True and "w1" in reason
  assert armed == [("omt_1",
                    {"command": "sleep 1", "description": "d",
                     "timeout_ms": 0})]


def test_an_isolated_fork_does_not_get_a_watch_armer(tmp_path):
  """A watch process is spawned on the HOST outside the branch's OS sandbox,
  so an isolated branch must never receive an armer."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()

    async def host_arm(_sess, _tool_input):
      raise AssertionError("an isolated branch must never arm a watch")

    mgr = _mgr(ch, [], tmp_path, arm_watch=host_arm)
    await mgr.open(isolated=True, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    return main.fork_agents[0].watch_armer, mgr

  armer, _mgr_inst = asyncio.run(_run())
  assert armer is None


def test_control_without_the_mode_gate_an_isolated_fork_reaches_the_armer(
    tmp_path,
):
  """Permanent control: with the mode gate bypassed, the isolated branch DOES
  get the armer — proving `_should_arm_watches` is what withholds it."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()

    async def host_arm(_sess, _tool_input):
      return True, "ok"

    mgr = _mgr(ch, [], tmp_path, arm_watch=host_arm)
    with mock.patch.object(ForkManager, "_should_arm_watches",
                           return_value=True):
      await mgr.open(isolated=True, main_agent=main,
                     anchor_msg_id="om_fork", parent_sid="psid",
                     project_dir=_proj(tmp_path), model="m", prompt="first")
      await asyncio.gather(*list(mgr._tasks))
    return main.fork_agents[0].watch_armer, mgr

  armer, _mgr_inst = asyncio.run(_run())
  assert armer is not None


def test_closing_a_fork_stops_its_watches(tmp_path):
  """The branch's worktree is about to be committed/reclaimed, so a watch
  writing into it must die with the branch — close() awaits stop_thread."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    stopped: list[str] = []

    async def stop_watches(thread_id):
      stopped.append(thread_id)
      return 1

    mgr = _mgr(ch, [], tmp_path, stop_watches=stop_watches)
    await mgr.open(isolated=False, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    await mgr.close("omt_1")
    return stopped

  assert asyncio.run(_run()) == ["omt_1"]


def test_a_daemon_shutdown_stops_a_branchs_watches(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    stopped: list[str] = []

    async def stop_watches(thread_id):
      stopped.append(thread_id)
      return 1

    mgr = _mgr(ch, [], tmp_path, stop_watches=stop_watches)
    await mgr.open(isolated=False, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    await mgr.shutdown()
    return stopped

  assert asyncio.run(_run()) == ["omt_1"]


def test_a_finished_branch_watch_wakes_its_branch_model(tmp_path):
  """A branch's watch ends → the BRANCH model gets the done prompt (tail
  included) as its next turn; the main chat's queue is untouched."""
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    pushed: list[object] = []
    ch.push_back = pushed.append  # type: ignore[method-assign]
    mgr.wake_for_watch(_watch("omt_1", tail=("build ok",)))
    await asyncio.gather(*list(mgr._tasks))
    return main.fork_agents[0].turns, pushed

  turns, pushed = asyncio.run(_run())
  assert turns[0] == "first"
  assert len(turns) == 2
  assert "build progress" in turns[1] and "build ok" in turns[1]
  assert pushed == [], "the main chat must not be involved"


def test_a_stopped_or_closing_or_unknown_branch_watch_never_wakes(tmp_path):
  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    sess = mgr.get("omt_1")
    assert sess is not None
    mgr.wake_for_watch(_watch("omt_1", status="stopped"))
    mgr.wake_for_watch(_watch("omt_nope"))
    sess.closing = True
    mgr.wake_for_watch(_watch("omt_1"))
    await asyncio.gather(*list(mgr._tasks))
    return main.fork_agents[0].turns

  assert asyncio.run(_run()) == ["first"]


def test_a_branch_watch_wakeup_is_capped_and_a_user_message_resets_it(
    tmp_path,
):
  """An instantly-ending watch must not ping-pong with its own wake-up turn
  forever; a real user message re-arms the budget."""
  from nemo.watches import MAX_WATCH_WAKE_TURNS

  async def _run():
    ch = _ThreadChannel()
    main = _FakeMainAgent()
    mgr = _mgr(ch, [], tmp_path)
    await mgr.open(isolated=False, main_agent=main,
                   anchor_msg_id="om_fork", parent_sid="psid",
                   project_dir=_proj(tmp_path), model="m", prompt="first")
    await asyncio.gather(*list(mgr._tasks))
    for _ in range(MAX_WATCH_WAKE_TURNS):
      mgr.wake_for_watch(_watch("omt_1"))
    mgr.wake_for_watch(_watch("omt_1"))  # over budget → notice, no turn
    await asyncio.gather(*list(mgr._tasks))
    turns_at_cap = list(main.fork_agents[0].turns)
    notices = [str(card) for _, card in ch.thread_cards]
    assert any("自动唤醒已达上限" in n for n in notices)
    assert mgr.route("omt_1", "keep going") is True
    await asyncio.gather(*list(mgr._tasks))
    mgr.wake_for_watch(_watch("omt_1"))
    await asyncio.gather(*list(mgr._tasks))
    return turns_at_cap, main.fork_agents[0].turns

  turns_at_cap, turns_after = asyncio.run(_run())
  assert len(turns_at_cap) == 1 + MAX_WATCH_WAKE_TURNS
  assert "keep going" in turns_after[-2]
  assert "build progress" in turns_after[-1]
  assert len(turns_after) == len(turns_at_cap) + 2


def test_a_branch_watch_routes_reports_and_cards_to_its_own_thread(tmp_path):
  """The watch manager callbacks the main loop wires use `watch.root_msg_id`
  as the thread anchor, so a branch watch's marker/reports never land in the
  main chat."""
  from nemo.agent import _post_monitor_marker
  from nemo.agent import MonitorCards

  async def _run():
    ch = _ThreadChannel()
    sent_anchor: list[str] = []

    async def send_in_thread(anchor, card):
      sent_anchor.append(anchor)
      return "om_t9", "omt_1"

    ch.send_card_in_thread = send_in_thread  # type: ignore[method-assign]
    monitors = MonitorCards()
    watch = _watch("omt_1")
    watch.root_msg_id = "om_root"
    await _post_monitor_marker(
      ch, "oc_test", monitors, label="watch", item_id=watch.watch_id,
      description=watch.description, command=watch.command,
      timeout_ms=watch.timeout_ms,
      record_sent=lambda _mid, _text: None,
      thread_anchor=watch.root_msg_id)
    return sent_anchor

  assert asyncio.run(_run()) == ["om_root"]


class _SteeringForkAgent(_FakeForkAgent):
  def __init__(self, *, refuse=False, dropped=False):
    super().__init__()
    self.opened = asyncio.Event()
    self.run_tool = asyncio.Event()
    self.tool_ready = asyncio.Event()
    self.finish = asyncio.Event()
    self.steers = []
    self.refuse = refuse
    self.dropped = dropped

  def supports_steering(self):
    return True

  async def submit_steer(self, text, message_id):
    from nemo.coding_agent import SteerReceipt
    self.steers.append((text, message_id))
    return None if self.refuse else SteerReceipt()

  def settle_steers(self, submitted):
    for _, receipt in submitted:
      receipt.disposition = "unconsumed" if self.dropped else "consumed"

  async def interrupt(self):
    self.finish.set()

  async def run_turn(self, prompt, on_event):
    if not self.turns:
      self.turns.append(prompt)
      self.opened.set()
      await self.run_tool.wait()
      await asyncio.to_thread(on_event, ProgressEvent("tool", "long tool", first=True))
      await asyncio.to_thread(on_event, AnswerEvent(f"answer for {prompt}"))
      self.tool_ready.set()
      await self.finish.wait()
      if self.steers and not (self.refuse or self.dropped):
        await asyncio.to_thread(on_event, AnswerEvent(f"answer for {self.steers[-1][0]}"))
    else:
      self.turns.append(prompt)
      await asyncio.to_thread(on_event, AnswerEvent(f"answer for {prompt}"))
    await asyncio.to_thread(on_event, DoneEvent(cost=0, usage={}))
    return 0, {}


def _test_steering_session(mgr, agent, name, *, writable=True):
  from nemo.fork import ForkSession
  sess = ForkSession(
    agent=agent, chat_id="oc_test", root_msg_id=f"root_{name}", thread_id=name,
    prompt0="", writable=writable,
  )
  mgr._forks[name] = sess
  mgr.route(name, f"initial {name}")
  return sess


def test_fork_followups_wait_for_a_tool_and_stay_on_their_own_agents(tmp_path):
  async def run():
    channel = _ThreadChannel()
    manager = _mgr(channel, [], tmp_path)
    cases = [
      (name, _SteeringForkAgent(), writable)
      for name, writable in (("fork_a", True), ("fork_b", True), ("consult", False))
    ]
    for name, agent, writable in cases:
      _test_steering_session(manager, agent, name, writable=writable)
      await asyncio.wait_for(agent.opened.wait(), 1)
      manager.route(name, "same text", message_id=f"message_{name}")
    await _wait_for(lambda: len(channel.reactions) >= 3, "pending reactions")
    for _, agent, _ in cases:
      assert not agent.steers
      agent.run_tool.set()
    await _wait_for(
      lambda: all(agent.steers for _, agent, writable in cases if writable),
      "steers on both forks",
    )
    for name, agent, writable in cases:
      assert agent.steers == ([("same text", f"message_{name}")] if writable else [])
      agent.finish.set()
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 3)
    for name, agent, writable in cases:
      assert agent.turns == ([f"initial {name}"] if writable else [f"initial {name}", "same text"])
      assert (("add", f"message_{name}", "Get") in channel.reactions) == writable

  asyncio.run(run())


def test_fork_steer_preserves_both_done_answers_and_the_next_turn(tmp_path):
  async def run():
    channel = _ThreadChannel()
    manager = _mgr(channel, [], tmp_path)
    agent = _SteeringForkAgent()
    agent.run_tool.set()
    sess = _test_steering_session(manager, agent, "branch")
    await asyncio.wait_for(agent.tool_ready.wait(), 1)
    manager.route("branch", "second question", message_id="follow")
    await _wait_for(lambda: ("add", "follow", "Get") in channel.reactions, "Get")
    agent.finish.set()
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    done = [card for _, card in channel.updates if cards.is_done_card(card)]
    assert len(done) == 1
    elements = done[0]["body"]["elements"]
    content = [e.get("content") for e in elements if e.get("tag") == "markdown"]
    assert content.index("answer for initial branch") < content.index("answer for second question")
    assert any(element.get("tag") == "hr" for element in elements)

    manager.route("branch", "next ordinary turn", message_id="next")
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    assert agent.turns == ["initial branch", "next ordinary turn"]
    assert (sess.root_msg_id, "answer for next ordinary turn") not in channel.thread_texts

  asyncio.run(run())


@pytest.mark.parametrize("stopped", [False, True])
def test_fork_steer_requeues_rejection_and_reverts_unconsumed_stop(tmp_path, stopped):
  async def run():
    channel = _ThreadChannel()
    manager = _mgr(channel, [], tmp_path)
    agent = _SteeringForkAgent(refuse=not stopped, dropped=stopped)
    agent.run_tool.set()
    sess = _test_steering_session(manager, agent, "branch")
    await asyncio.wait_for(agent.tool_ready.wait(), 1)
    manager.route("branch", "follow-up", message_id="follow")
    await _wait_for(lambda: bool(agent.steers), "submitted")
    if stopped:
      await _wait_for(lambda: ("add", "follow", "Get") in channel.reactions, "Get")
      seq = sess.active_seq
      manager.route("branch", "after /esc", message_id="esc", steer=False)
      await manager.interrupt("branch", expect_seq=seq)
    else:
      agent.finish.set()
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    assert agent.steers == [("follow-up", "follow")]
    assert agent.turns == ["initial branch", "after /esc" if stopped else "follow-up"]
    if stopped:
      assert any(op == "remove" and mid == "follow" for op, mid, _ in channel.reactions)

  asyncio.run(run())


def test_control_branch_without_the_tool_boundary_queues_instead_of_steering(tmp_path, monkeypatch):
  monkeypatch.setattr(ForkManager, "_fork_tool_boundary", lambda *_: None)

  async def run():
    manager = _mgr(_ThreadChannel(), [], tmp_path)
    agent = _SteeringForkAgent()
    _test_steering_session(manager, agent, "branch")
    await asyncio.wait_for(agent.opened.wait(), 1)
    manager.route("branch", "follow-up")
    agent.run_tool.set()
    await asyncio.wait_for(agent.tool_ready.wait(), 1)
    agent.finish.set()
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    assert agent.steers == []
    assert agent.turns == ["initial branch", "follow-up"]

  asyncio.run(run())


def test_fork_followups_arriving_during_the_initial_reaction_keep_their_order(tmp_path):
  async def run():
    reaction_pending = asyncio.Event()
    release_reaction = asyncio.Event()

    class ChannelWithSlowThinking(_ThreadChannel):
      async def add_reaction(self, message_id, emoji_type):
        if message_id == "initial" and emoji_type == "THINKING":
          reaction_pending.set()
          await release_reaction.wait()
        return await super().add_reaction(message_id, emoji_type)

    manager = _mgr(ChannelWithSlowThinking(), [], tmp_path)
    agent = _SteeringForkAgent()
    from nemo.fork import ForkSession
    manager._forks["branch"] = ForkSession(
      agent=agent, chat_id="oc_test", root_msg_id="om_root", thread_id="branch", prompt0="")
    manager.route("branch", "initial", message_id="initial")
    await asyncio.wait_for(reaction_pending.wait(), 1)
    manager.route("branch", "first follow-up", message_id="first")
    release_reaction.set()
    await asyncio.wait_for(agent.opened.wait(), 1)
    manager.route("branch", "second follow-up", message_id="second")
    agent.run_tool.set()
    await _wait_for(lambda: len(agent.steers) == 2, "both follow-ups")
    agent.finish.set()
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    assert agent.steers == [("first follow-up", "first"), ("second follow-up", "second")]
    assert agent.turns == ["initial"]

  asyncio.run(run())


def test_fork_clear_blocks_steering_into_turns_already_queued_before_reset(tmp_path):
  async def run():
    class ResetAgent(_SteeringForkAgent):
      def __init__(self):
        super().__init__()
        self.phase = 0
        self.prompts = []
        self.releases = [asyncio.Event(), asyncio.Event()]
        self.second_started = asyncio.Event()

      async def reset(self, project, model, resume=""):
        self.phase += 1

      async def run_turn(self, prompt, on_event):
        self.prompts.append((prompt, self.phase))
        position = len(self.prompts) - 1
        if position == 0:
          self.opened.set()
        elif position == 1:
          await asyncio.to_thread(on_event, ProgressEvent("tool", "doing queued work", first=True))
          self.second_started.set()
        if position < len(self.releases):
          await self.releases[position].wait()
        await asyncio.to_thread(on_event, DoneEvent(cost=0, usage={}))
        return 0, {}

    manager = _mgr(_ThreadChannel(), [], tmp_path)
    agent = ResetAgent()
    sess = _test_steering_session(manager, agent, "branch")
    await asyncio.wait_for(agent.opened.wait(), 1)
    manager.route("branch", "queued before clear")
    await asyncio.sleep(0)
    clear = asyncio.create_task(manager.clear("branch"))
    await _wait_for(lambda: sess.pending_clears == 1, "clear waiting for lock")
    agent.releases[0].set()
    await asyncio.wait_for(agent.second_started.wait(), 1)
    manager.route("branch", "arrived after clear")
    await asyncio.sleep(0)
    assert sess.steering is None
    agent.releases[1].set()
    assert await asyncio.wait_for(clear, 2)
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    assert agent.steers == []
    assert agent.prompts == [
      ("initial branch", 0), ("queued before clear", 0), ("arrived after clear", 1),
    ]

  asyncio.run(run())


def _exercise_two_queued_fork_closes(tmp_path, *, mark_closed_early):
  from nemo.fork import ForkSession

  class StopGatedAgent(_FakeForkAgent):
    def __init__(self):
      super().__init__()
      self.stopping = asyncio.Event()
      self.release = asyncio.Event()

    async def stop(self):
      self.stopping.set()
      await self.release.wait()
      self.stopped = True

  async def run():
    manager = _mgr(_ThreadChannel(), [], tmp_path)
    a, b = StopGatedAgent(), StopGatedAgent()
    for name, agent in (("a", a), ("b", b)):
      manager._forks[name] = ForkSession(
        agent=agent, chat_id="oc_test", root_msg_id=f"root_{name}", thread_id=name, prompt0="")

    async def close(name):
      if mark_closed_early:
        manager._forks[name].closing = True
      return await manager.close(name)

    first = asyncio.create_task(close("a"))
    await asyncio.wait_for(a.stopping.wait(), 1)
    second = asyncio.create_task(close("b"))
    await _wait_for(lambda: manager.get("b").close_requested, "second close queued")
    live_while_queued = manager.count()
    assert not b.stopping.is_set() and not b.stopped
    manager.route("b", "arrived during close")
    assert b.turns == []
    a.release.set()
    assert await asyncio.wait_for(first, 1)
    await asyncio.wait_for(b.stopping.wait(), 1)
    b.release.set()
    assert await asyncio.wait_for(second, 1)
    assert manager.count() == 0
    return live_while_queued

  return asyncio.run(run())


def test_fork_close_counts_agents_until_their_turn_to_stop(tmp_path):
  assert _exercise_two_queued_fork_closes(tmp_path, mark_closed_early=False) == 2


def test_control_marking_queued_forks_closed_early_drops_the_live_agent_count(tmp_path):
  assert _exercise_two_queued_fork_closes(tmp_path, mark_closed_early=True) == 0


def _exercise_watch_wake_steering(tmp_path, monkeypatch, *, allow_watch_steer):
  from nemo.fork import ForkSession

  if allow_watch_steer:
    spawn = ForkManager._spawn_turn

    def drop_watch_origin(self, sess, prompt, message_id="", *, steer=False,
                          watch_wake=False, prompt_summary=None):
      spawn(self, sess, prompt, message_id, steer=steer, prompt_summary=prompt_summary)

    monkeypatch.setattr(ForkManager, "_spawn_turn", drop_watch_origin)

  async def run():
    manager = _mgr(_ThreadChannel(), [], tmp_path)
    agent = _SteeringForkAgent()
    manager._forks["branch"] = ForkSession(
      agent=agent, chat_id="oc_test", root_msg_id="om_root", thread_id="branch", prompt0="")
    agent.run_tool.set()
    manager.wake_for_watch(_watch("branch"))
    await asyncio.wait_for(agent.tool_ready.wait(), 1)
    manager.route("branch", "human question", message_id="om_human")
    if allow_watch_steer:
      await _wait_for(lambda: bool(agent.steers), "unexpected steer into watch turn")
    agent.finish.set()
    await asyncio.wait_for(asyncio.gather(*list(manager._tasks)), 2)
    if allow_watch_steer:
      assert agent.steers == [("human question", "om_human")]
      assert len(agent.turns) == 1
    else:
      assert agent.steers == []
      assert agent.turns[1:] == ["human question"]

  asyncio.run(run())


def test_watch_wake_queues_ordinary_fork_followups(tmp_path, monkeypatch):
  _exercise_watch_wake_steering(tmp_path, monkeypatch, allow_watch_steer=False)


def test_control_dropping_watch_origin_steers_into_the_automatic_turn(tmp_path, monkeypatch):
  _exercise_watch_wake_steering(tmp_path, monkeypatch, allow_watch_steer=True)
