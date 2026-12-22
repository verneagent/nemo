"""Tests for abstract Channel and CodingAgent interfaces."""

import asyncio

import pytest

from nemo.channel import CardRef, Channel, IncomingMessage
from nemo.coding_agent import CodingAgent
from nemo.turn import ProgressEvent, AnswerEvent, DoneEvent


# ---------------------------------------------------------------------------
# IncomingMessage dataclass
# ---------------------------------------------------------------------------

def test_incoming_message_defaults():
  msg = IncomingMessage()
  assert msg.event_type == ""
  assert msg.chat_id == ""
  assert msg.text == ""
  assert msg.mentions == []
  assert msg.action_value == {}
  assert msg.raw == {}


def test_incoming_message_fields():
  msg = IncomingMessage(
    event_type="message",
    chat_id="oc_1",
    sender_id="ou_1",
    text="hello",
    msg_type="text",
  )
  assert msg.event_type == "message"
  assert msg.chat_id == "oc_1"
  assert msg.text == "hello"


# ---------------------------------------------------------------------------
# Concrete Channel implementation for testing
# ---------------------------------------------------------------------------

class FakeChannel(Channel):
  def __init__(self):
    self.messages = []
    self.sent_cards = []
    self.updated_cards = []
    self.sent_texts = []
    self._permission_active = False

  async def receive(self, timeout=300):
    if self.messages:
      return self.messages.pop(0)
    return None

  async def send_card(self, chat_id, card):
    self.sent_cards.append((chat_id, card))
    return f"om_{len(self.sent_cards)}"

  def push_back(self, message):
    self.messages.insert(0, message)

  async def update_card(self, message_id, card):
    self.updated_cards.append((message_id, card))
    return message_id

  async def send_text(self, chat_id, text):
    self.sent_texts.append((chat_id, text))
    return f"om_text_{len(self.sent_texts)}"

  async def download_image(self, message_id, image_key):
    return f"/tmp/{image_key}.png"

  async def download_file(self, message_id, file_key, file_name=""):
    return f"/tmp/{file_name or file_key}"

  async def add_reaction(self, message_id, emoji_type):
    pass

  async def remove_reaction(self, message_id, reaction_id):
    pass

  async def start(self):
    pass

  async def stop(self):
    pass

  async def get_bot_id(self):
    return "ou_bot"

  async def get_chat_members(self, chat_id):
    return [{"member_id": "ou_1"}, {"member_id": "ou_bot"}]

  @property
  def permission_active(self):
    return self._permission_active

  @permission_active.setter
  def permission_active(self, active):
    self._permission_active = active


def test_fake_channel_implements_interface():
  """FakeChannel should be a valid Channel subclass."""
  ch = FakeChannel()
  assert isinstance(ch, Channel)


def test_channel_send_card():
  async def _run():
    ch = FakeChannel()
    msg_id = await ch.send_card("oc_1", {"schema": "2.0"})
    assert msg_id.startswith("om_")
    assert len(ch.sent_cards) == 1
  asyncio.run(_run())


def test_channel_receive_empty():
  async def _run():
    ch = FakeChannel()
    result = await ch.receive(timeout=0.01)
    assert result is None
  asyncio.run(_run())


def test_channel_receive_message():
  async def _run():
    ch = FakeChannel()
    ch.messages.append(IncomingMessage(text="hello"))
    msg = await ch.receive()
    assert msg.text == "hello"
  asyncio.run(_run())


def test_channel_update_card():
  async def _run():
    ch = FakeChannel()
    await ch.update_card("om_1", {"body": {}})
    assert len(ch.updated_cards) == 1
  asyncio.run(_run())


def test_channel_send_text():
  async def _run():
    ch = FakeChannel()
    msg_id = await ch.send_text("oc_1", "hi")
    assert msg_id.startswith("om_text_")
  asyncio.run(_run())


# ---------------------------------------------------------------------------
# Turn-card transport defaults (CARDKIT_PLAN.md Stage A2)
#
# The defaults are the minimal implementation a non-Lark channel inherits;
# LarkChannel overrides them with the CardKit entity transport (the only
# turn-card transport there).
# ---------------------------------------------------------------------------

def test_send_turn_card_defaults_to_a_plain_send():
  async def _run():
    ch = FakeChannel()
    ref = await ch.send_turn_card("oc_1", {"schema": "2.0"})
    assert ref.message_id == "om_1"
    assert ref.card_id == ""
    assert ch.sent_cards == [("oc_1", {"schema": "2.0"})]
  asyncio.run(_run())


def test_update_turn_card_routes_final_updates_to_update_card():
  async def _run():
    ch = FakeChannel()
    ref = await ch.update_turn_card(
      CardRef("om_9"), {"body": {}}, force=True)
    assert ch.updated_cards == [("om_9", {"body": {}})]
    assert ref.message_id == "om_9"
    assert ref.card_id == ""
  asyncio.run(_run())


def test_update_turn_card_routes_progress_to_update_progress_card():
  async def _run():
    ch = FakeChannel()
    progress_calls: list[tuple[str, object]] = []

    async def fake_progress(message_id, card):
      progress_calls.append((message_id, card))
      return f"om_replaced_by_{message_id}"

    ch.update_progress_card = fake_progress  # type: ignore[method-assign]
    ref = await ch.update_turn_card(
      CardRef("om_9"), {"body": {}}, force=False)
    assert progress_calls == [("om_9", {"body": {}})]
    assert ch.updated_cards == []  # the FINAL path must not be used
    # A replacement card (uneditable original) surfaces through the ref.
    assert ref.message_id == "om_replaced_by_om_9"
  asyncio.run(_run())


def test_update_turn_card_refuses_an_entity_ref_on_a_legacy_channel():
  """A legacy PATCH on an entity message destroys its element structure
  (Phase 0 G1, verified live) — the default channel must refuse loudly
  instead of degrading silently."""
  async def _run():
    ch = FakeChannel()
    with pytest.raises(ValueError, match="entity card_id"):
      await ch.update_turn_card(
        CardRef("om_1", card_id="card_1"), {"body": {}})
    assert ch.updated_cards == []
  asyncio.run(_run())


def test_card_ref_is_immutable():
  ref = CardRef("om_1", card_id="card_1")
  with pytest.raises(AttributeError):  # FrozenInstanceError
    ref.card_id = "card_2"  # type: ignore[misc]


def test_channel_get_bot_id():
  async def _run():
    ch = FakeChannel()
    bot_id = await ch.get_bot_id()
    assert bot_id == "ou_bot"
  asyncio.run(_run())


def test_channel_get_chat_members():
  async def _run():
    ch = FakeChannel()
    members = await ch.get_chat_members("oc_1")
    assert len(members) == 2
  asyncio.run(_run())


# ---------------------------------------------------------------------------
# Concrete CodingAgent implementation for testing
# ---------------------------------------------------------------------------

class FakeAgent(CodingAgent):
  def __init__(self):
    self.turns = []
    self._interrupted = False

  async def run_turn(self, prompt, on_event):
    self.turns.append(prompt)
    on_event(ProgressEvent(kind="tool", summary="Read /a/b.py", first=True))
    on_event(AnswerEvent(text="response"))
    on_event(DoneEvent(cost=0.01, usage={"input_tokens": 100}))
    return 0.01, {"input_tokens": 100}

  async def interrupt(self):
    self._interrupted = True

  async def reset(self, project_dir, model, resume=""):
    self.turns.clear()

  async def start(self, project_dir, model, resume=""):
    pass

  async def stop(self):
    pass


def test_fake_agent_implements_interface():
  agent = FakeAgent()
  assert isinstance(agent, CodingAgent)


def test_agent_run_turn():
  async def _run():
    agent = FakeAgent()
    events = []
    await agent.run_turn("fix the bug", lambda e: events.append(e))
    assert len(events) == 3
    assert isinstance(events[0], ProgressEvent)
    assert isinstance(events[1], AnswerEvent)
    assert events[1].text == "response"
    assert isinstance(events[2], DoneEvent)
    assert agent.turns == ["fix the bug"]
  asyncio.run(_run())


def test_agent_interrupt():
  async def _run():
    agent = FakeAgent()
    assert not agent._interrupted
    await agent.interrupt()
    assert agent._interrupted
  asyncio.run(_run())


def test_agent_reset():
  async def _run():
    agent = FakeAgent()
    agent.turns.append("old")
    await agent.reset("/tmp", "claude")
    assert agent.turns == []
  asyncio.run(_run())


# ---------------------------------------------------------------------------
# fork() — read-only forked sub-session (Claude-only)
# ---------------------------------------------------------------------------

def test_project_slug_matches_cli_rule():
  """The CLI slug is realpath + every non-alphanumeric char → '-' (NOT a
  naive '/'→'-'). _seed_fork_transcript and trailing_note depend on matching
  it byte-for-byte. Pinned against a real observed slug."""
  from nemo.claude_agent import _project_slug
  # '.' and '_' both collapse to '-'; '/.' becomes '--'.
  assert _project_slug("/Users/me/.foo_bar/baz") == "-Users-me--foo-bar-baz"
  # Mirrors an actually-observed ~/.claude/projects entry.
  assert (_project_slug("/Users/dinghaozeng/.supacode/repos/fived/legal-doc")
          == "-Users-dinghaozeng--supacode-repos-fived-legal-doc")


def test_base_agent_does_not_support_fork():
  """Non-Claude adapters inherit the unsupported defaults, and the base
  refuses an inheriting `/fork` until the adapter opts in (fail closed): a
  new adapter that forgets must not get a silent privilege escalation."""
  agent = FakeAgent()
  assert agent.supports_fork() is False
  assert agent.full_access_refusal(), "the base must refuse, not allow"
  async def _run():
    assert await agent.fork("sess", "/proj", "claude") is None
  asyncio.run(_run())


def test_base_agent_does_not_support_steering():
  """Adapters that can't inject mid-turn (Codex / OpenCode) inherit the
  unsupported default, so the host falls back to queuing."""
  agent = FakeAgent()
  assert agent.supports_steering() is False
  async def _run():
    assert await agent.steer("nudge") is False
  asyncio.run(_run())


def _make_fork_agent():
  from nemo.claude_agent import ClaudeCodingAgent
  a = ClaudeCodingAgent({}, "oc_test", None, FakeChannel(), read_only=True)
  a._scratch_dir = "/tmp/nemo_fork_scratch_test"  # normally tempfile.mkdtemp
  return a


def test_claude_supports_fork():
  from nemo.claude_agent import ClaudeCodingAgent
  a = ClaudeCodingAgent({}, "oc_test", None, FakeChannel())
  assert a.supports_fork() is True


def test_a_session_that_asks_for_approval_refuses_a_full_access_fork():
  """A default branch inherits the session's permissions; a session that
  gates tools on approval has none it can hand over (a fork turn cannot show
  an approval card), so it refuses instead of running unapproved."""
  from nemo.claude_agent import ClaudeCodingAgent
  bypass = ClaudeCodingAgent(
    {}, "oc_test", None, FakeChannel(),
    permission_mode="bypassPermissions")
  assert bypass.full_access_refusal() == ""

  for mode in ("default", "acceptEdits", "plan"):
    a = ClaudeCodingAgent({}, "oc_test", None, FakeChannel(),
                          permission_mode=mode)
    refusal = a.full_access_refusal()
    assert refusal, mode
    assert "--isolated" in refusal, mode


def test_a_direct_fork_call_cannot_skip_the_approval_gate():
  """`ForkManager.open` refuses, but the ADAPTER must not hand an unapproved
  branch to any direct caller either — a future command, a helper, or a new
  wiring path that bypasses the manager."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import ForkWorkspaceSpec
  a = ClaudeCodingAgent({}, "oc_test", None, FakeChannel(),
                        permission_mode="plan")

  async def _run():
    with pytest.raises(RuntimeError, match="permission-mode plan"):
      await a.fork("sid", "/Users/me/proj", "m",
                   workspace=ForkWorkspaceSpec(
                     path="/tmp/ws", full_access=True))

  asyncio.run(_run())


def test_control_without_the_adapter_gate_a_direct_fork_starts_unapproved():
  """Permanent control: with the adapter check patched away the same direct
  call proceeds into the (mocked) SDK start — an unapproved branch."""
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import ForkWorkspaceSpec
  a = ClaudeCodingAgent({}, "oc_test", None, FakeChannel(),
                        permission_mode="plan")

  class _Started(Exception):
    pass

  async def _run():
    with mock.patch.object(type(a), "full_access_refusal", return_value=""), \
         mock.patch.object(type(a), "start",
                           new=mock.AsyncMock(side_effect=_Started)):
      with pytest.raises(_Started):
        await a.fork("sid", "/Users/me/proj", "m",
                     workspace=ForkWorkspaceSpec(
                       path="/tmp/ws", full_access=True))

  asyncio.run(_run())


def test_control_without_the_gate_a_plan_session_branch_runs_unapproved():
  """Permanent control: the OPTIONS builder still hard-codes
  `bypassPermissions` and passes no sandbox key for a full-access branch
  (that is what "inherits the session's settings" means for the usual bypass
  session). The refusal gate is the ONLY thing keeping a `plan`/`default`
  parent from producing exactly this — a branch with more privilege than its
  chat."""
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import ForkWorkspaceSpec
  a = ClaudeCodingAgent(
    {}, "oc_test", None, FakeChannel(), permission_mode="plan",
    read_only=True,
    workspace=ForkWorkspaceSpec(path="/tmp/ws", full_access=True))
  with mock.patch.object(type(a), "full_access_refusal", return_value=""):
    assert a.full_access_refusal() == ""   # the gate is gone
  opts = a._build_fork_options("/Users/me/proj", "claude-x")
  assert opts.permission_mode == "bypassPermissions"
  assert opts.sandbox is None


def test_fork_options_disallow_file_mutators_keep_investigative():
  a = _make_fork_agent()
  opts = a._build_fork_options("/Users/me/proj", "claude-x")
  for t in ("Write", "Edit", "NotebookEdit", "Agent", "Skill"):
    assert t in opts.disallowed_tools, f"{t} must be disallowed in a fork"
  assert "Write" not in opts.allowed_tools
  # Investigative tools stay so the fork can actually do work.
  assert "Bash" in opts.allowed_tools
  assert "Read" in opts.allowed_tools
  assert "Grep" in opts.allowed_tools


def test_fork_options_load_no_settings_sources():
  """A user-level ``permissions.allow: ["Write"]`` would pre-approve Write,
  so the call would never reach the fork's path guard (a pre-approved tool
  is not sent to can_use_tool). The writable fork therefore loads NO
  settings at all — its confinement must not depend on the user's config."""
  a = _make_fork_agent()
  opts = a._build_fork_options("/Users/me/proj", "claude-x")
  assert opts.setting_sources == []


def test_fork_options_sandbox_and_scratch_cwd():
  """The project must NOT be cwd (cwd is sandbox-writable); it lives outside
  the workspace so the sandbox blocks writes to it while reads still work."""
  a = _make_fork_agent()
  opts = a._build_fork_options("/Users/me/proj", "claude-x")
  assert opts.sandbox == {"enabled": True, "autoAllowBashIfSandboxed": True}
  assert opts.cwd == a._scratch_dir
  assert opts.cwd != "/Users/me/proj"
  assert opts.permission_mode == "bypassPermissions"


def test_fork_options_fork_session_only_from_parent():
  """fork_session=True only while resuming the parent transcript; once the
  fork's own session id is live we must not re-fork each turn/reconnect."""
  a = _make_fork_agent()
  a._fork_parent_id = "parent_sess"
  forked = a._build_fork_options("/p", "m", resume="parent_sess")
  assert forked.fork_session is True
  assert forked.resume == "parent_sess"
  cont = a._build_fork_options("/p", "m", resume="fork_own_sess")
  assert cont.fork_session is False
  assert cont.resume == "fork_own_sess"


# --- Codex fork: rollout-copy + read-only sandbox ---

def test_codex_supports_fork():
  from nemo.codex_agent import CodexCodingAgent
  a = CodexCodingAgent({}, "", None, None)
  assert a.supports_fork() is True
  # No approval gate exists on this backend, so an inheriting branch is fine
  # (the mode is the sandbox alone) — and the adapter says so explicitly,
  # since the base now fails closed.
  assert a.full_access_refusal() == ""


def test_codex_fork_command_uses_read_only_sandbox():
  """A read-only fork passes --sandbox read-only; a normal codex turn does
  not (it stays full-access). cwd is the project — Codex resume is keyed by
  rollout id, and read-only blocks writes regardless of cwd."""
  from nemo.codex_agent import CodexCodingAgent
  fork = CodexCodingAgent({}, "", None, None, read_only=True)
  fork._project_dir, fork._model, fork._session_id = "/Users/me/proj", "gpt-5.5", "fork_abc"
  cmd = fork._build_command()
  assert "--sandbox" in cmd and cmd[cmd.index("--sandbox") + 1] == "read-only"
  assert cmd[cmd.index("--cwd") + 1] == "/Users/me/proj"

  normal = CodexCodingAgent({}, "", None, None)
  normal._project_dir, normal._model = "/p", "gpt-5.5"
  assert "--sandbox" not in normal._build_command()


def test_codex_fork_prompt_prepends_directive_once():
  """The fork directive is injected on the fork's first turn only (the
  resume-a-copy path skips the normal system-prompt injection)."""
  from nemo.codex_agent import CodexCodingAgent
  a = CodexCodingAgent({}, "", None, None, read_only=True)
  a._project_dir, a._session_id = "/Users/me/proj", "fork_abc"
  p1 = a._prepare_prompt("hello")
  assert "FORK MODE" in p1 and "/Users/me/proj" in p1 and p1.endswith("hello")
  p2 = a._prepare_prompt("again")
  assert "FORK MODE" not in p2
