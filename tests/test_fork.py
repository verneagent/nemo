"""Tests for nemo.fork — the /fork ForkManager (open / route / close).

Deterministic: fakes stand in for the channel and the fork agent, so these
cover the manager's logic without a live SDK. The workspace is real (a plain
copy of a tiny temp project), because open() builds it. End-to-end behaviour
(real fork_session branch + OS sandbox) is validated separately.
"""

import asyncio
import base64
import os
import re
import subprocess
from unittest import mock

import pytest

from nemo import cards, fork_workspace
from nemo.channel import CardRef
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
  def __init__(self):
    self.turns = []
    self.stopped = False
    self.reply_anchor = None
    self.resets = []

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
  def __init__(self, threads=True):
    self._threads = threads
    self.thread_cards = []   # (anchor, card)
    self.updates = []        # (mid, card)
    # One card transport: every turn card is a CardKit entity.
    self.previews = []       # (mid, text)
    self.streamed = []       # (mid, text)
    self.ticks = []          # (mid, content)
    self.forces = []         # the ``force`` flag of each update_turn_card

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

  async def tick_entity_clock(self, ref, content):
    if not ref.card_id:
      return False
    self.ticks.append((ref.message_id, content))
    return True

  async def send_text_in_thread(self, anchor, text):
    self.thread_texts = getattr(self, "thread_texts", [])
    self.thread_texts.append((anchor, text))
    return "om_text"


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

    class _BlockingFork:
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
  Thinking panel, ⏱ on the answer line (the entity card, the only one).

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


def test_a_fork_clock_ticks_the_entity_answer_element(tmp_path, monkeypatch):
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
    assert ch.ticks and "fork says hi" in ch.ticks[-1][1]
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


def test_control_without_the_transport_choice_a_fork_card_has_a_header(
  tmp_path, monkeypatch,
):
  """Permanent control: force the old unconditional legacy builder and the
  fork card regains the header — proving the selection is what removes it."""
  from nemo import fork as fork_module

  def _legacy_only(*, elapsed=0, **kwargs):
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
  branch, close_card_id)."""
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
  assert "could not be read" in text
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
  assert "nothing was merged" in str(card)  # the original close note
  # The Discard button is gone (deleting a merged branch would not undo the
  # merge), so the card names the command that still works.
  assert "git branch -D" in str(card)
  assert _card_buttons(card) == []
  assert card_id not in mgr._close_notes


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

    class _Blocking:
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
  """close() pops the session before taking the lock, so a clear queued
  behind a turn must notice the branch is gone instead of reconnecting a
  client its owner already stopped."""
  async def _run():
    started = asyncio.Event()
    release = asyncio.Event()

    class _Blocking:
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
