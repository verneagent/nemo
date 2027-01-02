"""Tests for nemo.commands — built-in agent commands."""

import asyncio
import os
import threading
from types import SimpleNamespace
from unittest.mock import patch
import unittest.mock

from nemo import commands
from nemo.commands import (
  try_dispatch, is_inline_safe, fork_thread_command, AgentContext)


def _ctx():
  return AgentContext(model="opus", project_dir="/tmp/test", start_time=0)


def _dispatch_with_uncached_doubao_catalog(monkeypatch):
  ctx = _ctx()
  ctx.agent = "doubao"
  caller = threading.get_ident()
  calls = []

  def model_list(_project_dir):
    calls.append(threading.get_ident() == caller)
    return ()

  monkeypatch.setattr("nemo.agent_factory.doubao_models", model_list)
  result = asyncio.run(commands.dispatch_message("/model seed", ctx, internal=True))
  assert result == (True, "__model__:seed")
  return calls


def test_internal_doubao_model_validation_runs_off_loop(monkeypatch):
  assert _dispatch_with_uncached_doubao_catalog(monkeypatch) == [False]


def test_control_synchronous_model_dispatch_blocks_the_loop(monkeypatch):
  async def inline(fn, *args, **kwargs):
    return fn(*args, **kwargs)

  monkeypatch.setattr(commands, "asyncio", SimpleNamespace(to_thread=inline))
  assert _dispatch_with_uncached_doubao_catalog(monkeypatch) == [True]


def test_clear_commands():
  handled, resp = try_dispatch("/clear", _ctx())
  assert handled
  assert resp == "__clear__"


def test_bare_words_are_not_commands():
  for text in (
      "clear", "清空", "重置", "restart", "upgrade", "ping", "cost",
      "usage", "tokens", "version", "pid", "help", "帮助", "diag",
      "dissolve", "exit", "autoapprove on", "autoesc on",
  ):
    handled, resp = try_dispatch(text, _ctx())
    assert not handled, text
    assert resp is None


def test_undo_clear_commands():
  for cmd in ("/undo-clear", "/undoclear", "/undo"):
    handled, resp = try_dispatch(cmd, _ctx())
    assert handled, f"{cmd!r} should be handled"
    assert resp == "__undo_clear__", f"{cmd!r} → {resp!r}"


def test_undo_clear_not_inline_safe():
  """/undo-clear must NOT be inline-safe — it triggers _restart_client(resume=…)
  which can't run mid-turn."""
  _, resp = try_dispatch("/undo-clear", _ctx())
  assert not is_inline_safe(resp)


def test_restart_command_not_inline_safe():
  handled, resp = try_dispatch("/restart", _ctx())
  assert handled
  assert resp == "__restart__"
  assert not is_inline_safe(resp)


def test_upgrade_command_not_inline_safe():
  handled, resp = try_dispatch("/upgrade", _ctx())
  assert handled
  assert resp == "__upgrade__"
  assert not is_inline_safe(resp)


def test_upgrade_check_command_is_inline_safe():
  handled, resp = try_dispatch("/upgrade check", _ctx())
  assert handled
  assert resp == "__upgrade_check__"
  assert is_inline_safe(resp)


def test_session_rm_command():
  handled, resp = try_dispatch("/session rm abc123", _ctx())
  assert handled
  assert resp == "__session_rm__:abc123"


def test_session_purge_command_with_and_without_target():
  handled, resp = try_dispatch("/session purge abc123", _ctx())
  assert handled
  assert resp == "__session_purge__:abc123"

  handled, resp = try_dispatch("/session purge", _ctx())
  assert handled
  assert resp == "__session_purge__:"


def test_session_recall_command_with_uuid():
  handled, resp = try_dispatch("/session recall abc123", _ctx())
  assert handled
  assert resp == "__session_recall__:abc123"
  # Recall doesn't restart the SDK (it injects an internal turn), so it
  # stays inline-safe.
  assert is_inline_safe(resp)


def test_session_recall_no_arg_emits_picker():
  for cmd in ("/session recall", "/session recall   "):
    handled, resp = try_dispatch(cmd, _ctx())
    assert handled, cmd
    assert resp == "__session_picker__", f"{cmd!r} → {resp!r}"
    assert is_inline_safe(resp)


def test_session_info_command_with_and_without_target():
  handled, resp = try_dispatch("/session info abc123", _ctx())
  assert handled
  assert resp == "__session_info__:abc123"

  handled, resp = try_dispatch("/session info", _ctx())
  assert handled
  assert resp == "__session_info__:"
  assert is_inline_safe(resp)


def test_btw_with_question():
  handled, resp = try_dispatch("/btw what was that config file", _ctx())
  assert handled
  assert resp == "__btw__:what was that config file"
  # Side questions don't restart the SDK → must be inline-safe so they
  # can run during a turn without being deferred.
  assert is_inline_safe(resp)


def test_btw_multiline_question():
  handled, resp = try_dispatch("/btw line one\nline two", _ctx())
  assert handled
  assert resp == "__btw__:line one\nline two"


def test_btw_no_arg_shows_usage():
  handled, resp = try_dispatch("/btw", _ctx())
  assert handled
  assert resp is not None and not resp.startswith("__btw__:")
  assert "Usage:" in resp


def test_bare_btw_is_not_a_command():
  """Bare 'btw' (no slash) is too common in casual follow-ups to hijack."""
  handled, _ = try_dispatch("btw, also fix the typo above", _ctx())
  assert not handled


def test_fork_with_prompt():
  handled, resp = try_dispatch("/fork investigate the auth flow", _ctx())
  assert handled
  assert resp == "__fork__:investigate the auth flow"
  # Opening a fork spawns a separate SDK client (not a MAIN-client restart),
  # so it must be inline-safe to start concurrently during a running turn.
  assert is_inline_safe(resp)


def test_fork_multiline_prompt():
  handled, resp = try_dispatch("/fork line one\nline two", _ctx())
  assert handled
  assert resp == "__fork__:line one\nline two"


def test_fork_close():
  from nemo.commands import is_fork_close
  handled, resp = try_dispatch("/fork close", _ctx())
  assert handled
  assert resp == "__fork_close__"
  assert is_inline_safe(resp)
  assert is_fork_close("/fork close")
  assert is_fork_close("  /Fork   close  ")
  assert not is_fork_close("/fork closely look at this")


def test_fork_merge_is_a_thread_command():
  from nemo.commands import fork_thread_command

  assert fork_thread_command("/fork merge") == ("merge", "")
  handled, response = try_dispatch("/fork merge", _ctx())
  assert handled and "inside the writable fork's thread" in response


def test_a_flag_prefixed_close_still_closes():
  """A flag-stripped `close` closes, it does not open a branch whose prompt
  is the word "close" (which spawned a worktree + subprocess for it)."""
  for text in ("/fork --isolated close", "/fork --safe close",
               "/fork --fresh close", "/fork --fresh --isolated close",
               "/consult --fresh close", "/consult --clean close"):
    handled, resp = try_dispatch(text, _ctx())
    assert handled, text
    assert resp == "__fork_close__", text


def test_control_a_close_check_before_the_strip_opens_a_branch():
  """Permanent control: the pre-fix ORDER, built from the real primitives.

  This is an ordering fix, so `mock.patch.object` cannot express it — no
  helper's return value encodes which statement runs first. The control
  therefore replays the old order through the SAME `strip_branch_flags` and
  `fork_kind` the dispatcher uses, and shows the bug: the close check sees
  the raw argument, the branch opens, and the prompt is the word "close".
  The production order itself is pinned structurally by
  `test_the_close_check_runs_after_flag_stripping`.
  """
  import re as _re
  m = _re.match(r"^/fork(?:\s+(.+))?$", "/fork --isolated close",
                _re.IGNORECASE | _re.DOTALL)
  arg = (m.group(1) or "").strip()
  # OLD order: none of the flags are stripped before this comparison.
  assert arg.lower() != "close"
  fresh, isolated, arg = commands.strip_branch_flags(arg)
  assert arg == "close"
  assert f"{commands.fork_kind(writable=True, fresh=fresh, isolated=isolated)}:{arg}" == (
    "__fork_safe__:close"), (
    "the old order must be shown to open a branch, not close")


def test_the_close_check_runs_after_flag_stripping():
  """Structural pin for the order, in BOTH routers.

  Swapping these two statements is invisible to behaviour tests written
  against either reading, so assert it in the source: flag stripping must
  precede the `close` comparison in `try_dispatch` and in
  `fork_thread_command`. A future edit that moves the check back (or adds a
  second close check above the strip) fails here.
  """
  import ast
  import inspect
  import textwrap

  def _order(fn) -> tuple[int, int]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    strip = [
      n.lineno for n in ast.walk(tree)
      if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
      and n.func.id == "strip_branch_flags"]
    close = [
      n.lineno for n in ast.walk(tree)
      if isinstance(n, ast.Compare)
      and isinstance(n.left, ast.Call)
      and isinstance(n.left.func, ast.Attribute)
      and n.left.func.attr == "lower"
      and any(isinstance(c, ast.Constant) and c.value == "close"
              for c in n.comparators)]
    assert strip and close, (
      f"{fn.__name__}: no strip_branch_flags call or no `x.lower() == 'close'`"
      " comparison found — this pin no longer describes the code")
    return min(strip), min(close)

  for fn in (try_dispatch, fork_thread_command):
    strip_line, close_line = _order(fn)
    assert strip_line < close_line, (
      f"{fn.__name__}: the `close` check must come AFTER flag stripping "
      f"(strip line {strip_line}, close line {close_line})")


def test_fork_no_arg_shows_usage():
  handled, resp = try_dispatch("/fork", _ctx())
  assert handled
  assert resp is not None and not resp.startswith("__fork__:")
  assert "Usage:" in resp
  assert "/consult" in resp, "the read-only alternative must be named"


def test_fork_fresh_starts_a_clean_context_branch():
  """`--fresh` must be a distinct kind so the daemon passes NO parent session."""
  handled, resp = try_dispatch("/fork --fresh investigate the auth flow",
                               _ctx())
  assert handled
  assert resp == "__fork_fresh__:investigate the auth flow"
  assert is_inline_safe(resp)


def test_a_branch_inherits_the_parent_settings_by_default():
  """`/fork` is not a narrower session: it inherits the main chat's settings
  (there is no flag to pass), so the token is the plain writable kind."""
  handled, resp = try_dispatch("/fork fix the flaky test", _ctx())
  assert handled
  assert resp == "__fork__:fix the flaky test"


def test_isolated_flag_opts_into_the_sandbox():
  handled, resp = try_dispatch("/fork --isolated review the diff", _ctx())
  assert handled
  assert resp == "__fork_safe__:review the diff"
  # alias
  handled, resp = try_dispatch("/fork --safe review the diff", _ctx())
  assert resp == "__fork_safe__:review the diff"


def test_fork_flags_stack_in_any_order():
  for text in ("/fork --fresh --isolated go", "/fork --isolated --fresh go"):
    handled, resp = try_dispatch(text, _ctx())
    assert handled
    assert resp == "__fork_fresh_safe__:go", text


def test_unsafe_is_an_explicit_spelling_of_the_default():
  """`--unsafe`/`--yolo` predate the default changing; accepting them keeps
  an old note working without a second code path."""
  for text in ("/fork --unsafe go", "/fork --yolo go"):
    handled, resp = try_dispatch(text, _ctx())
    assert resp == "__fork__:go", text


def test_fork_usage_names_the_inherited_settings_and_the_isolation_flag():
  handled, usage = try_dispatch("/fork", _ctx())
  assert handled
  assert "inherits" in usage and "--isolated" in usage


def test_fork_kind_round_trips_through_the_dispatch_token():
  """`fork_kind` and `parse_fork_kind` are the two halves of one wire format;
  a mismatch silently opens the wrong kind of branch."""
  from nemo.commands import fork_kind, parse_fork_kind
  for writable in (True, False):
    for fresh in (True, False):
      for isolated in (True, False):
        if not writable and isolated:
          continue
        kind = fork_kind(writable=writable, fresh=fresh, isolated=isolated)
        assert parse_fork_kind(kind) == (writable, fresh, isolated), kind
        # The dispatch sites gate on this tuple, so a token missing from it
        # falls through as an ordinary response and the branch never opens.
        assert f"{kind}:" in commands.FORK_DISPATCH_PREFIXES, kind


def test_consult_never_consumes_an_isolation_flag():
  """`/consult` has no sandboxed-workspace mode; `--isolated` must stay
  prompt text rather than being silently swallowed."""
  handled, resp = try_dispatch("/consult --isolated look at this", _ctx())
  assert handled
  assert resp == "__consult__:--isolated look at this"


def test_consult_keeps_fork_only_spellings_as_prompt_text():
  """`--unsafe` / `--yolo` are `/fork`-only spellings of the inheriting
  default. `/consult` used to consume them, silently deleting words from the
  prompt the model was asked to act on."""
  for flag in ("--unsafe", "--yolo"):
    handled, resp = try_dispatch(f"/consult {flag} look at this", _ctx())
    assert handled
    assert resp == f"__consult__:{flag} look at this"


def test_control_without_the_guard_a_fork_only_flag_is_eaten():
  """Permanent control: reproduce the pre-fix `_strip_flags` (which only
  special-cased `--isolated`) and show the token vanishing from `/consult`."""
  def _old_strip_flags(arg, *, branch_flags):
    fresh = isolated = False
    rest = arg.strip()
    while True:
      m = commands._BRANCH_FLAG_RE.match(rest)
      if not m:
        break
      flag = commands._BRANCH_FLAGS[m.group(1).lower()]
      if flag == "isolated" and not branch_flags:
        break
      if flag == "fresh":
        fresh = True
      elif flag == "isolated":
        isolated = True
      rest = (m.group(2) or "").strip()
    return fresh, isolated, rest

  with patch.object(commands, "_strip_flags", _old_strip_flags):
    handled, resp = try_dispatch("/consult --unsafe look at this", _ctx())
  assert handled
  assert resp == "__consult__:look at this"


def test_consult_fresh_and_clean_are_the_same_clean_context_branch():
  handled, resp = try_dispatch("/consult --clean review the diff", _ctx())
  assert handled
  assert resp == "__consult_fresh__:review the diff"
  handled, resp = try_dispatch("/consult --fresh review the diff", _ctx())
  assert resp == "__consult_fresh__:review the diff"
  # Both spellings of the SAME flag may lead; each is consumed (a duplicate
  # synonym is not prompt text), and one clean-context mode results.
  handled, resp = try_dispatch("/consult --fresh --clean review the diff", _ctx())
  assert resp == "__consult_fresh__:review the diff"


def test_a_fresh_flag_with_no_prompt_is_a_usage_error_not_a_prompt():
  handled, resp = try_dispatch("/fork --fresh", _ctx())
  assert handled
  assert resp is not None
  assert not resp.startswith("__fork")
  assert "Usage:" in resp


def test_a_prompt_that_merely_starts_with_fresh_is_not_a_flag():
  """`fresh` as a word is common prose; only the leading `--fresh` counts."""
  handled, resp = try_dispatch("/fork fresh look at the parser", _ctx())
  assert handled
  assert resp == "__fork__:fresh look at the parser"
  handled, resp = try_dispatch("/fork take a fresh look at the parser", _ctx())
  assert resp == "__fork__:take a fresh look at the parser"


def test_consult_is_the_read_only_branch():
  handled, resp = try_dispatch("/consult review the diff", _ctx())
  assert handled
  assert resp == "__consult__:review the diff"
  assert is_inline_safe(resp)
  # The usage text must say it cannot write, or users will expect edits.
  handled, usage = try_dispatch("/consult", _ctx())
  assert handled and "READ-ONLY" in usage


def test_consult_close_works_like_fork_close():
  from nemo.commands import is_fork_close
  handled, resp = try_dispatch("/consult close", _ctx())
  assert handled
  assert resp == "__fork_close__"
  assert is_fork_close("/consult close")


def test_fork_thread_command_classification():
  from nemo.commands import fork_thread_command
  # Commands a branch thread actually honours.
  assert fork_thread_command("/fork close") == ("close", "")
  assert fork_thread_command("/consult close") == ("close", "")
  assert fork_thread_command("/esc") == ("esc", "")
  assert fork_thread_command("/esc now try the other file") == (
    "esc", "now try the other file")
  assert fork_thread_command("/help") == ("help", "")
  # `/clear` is honoured here — it resets THIS branch, not the main session.
  assert fork_thread_command("/clear") == ("clear", "")
  # Other main-chat commands are refused by name...
  assert fork_thread_command("/model claude-opus-4-6") == ("refuse", "model")
  assert fork_thread_command("/restart") == ("refuse", "restart")
  assert fork_thread_command("/compact") == ("refuse", "compact")
  # ...including opening a branch from a branch.
  assert fork_thread_command("/fork fix it") == ("refuse", "fork")


def test_a_flag_prefixed_close_closes_inside_a_branch_thread():
  """A user who opened with `/fork --isolated …` mirrors that spelling to
  close. The branch router must strip flags before the close check, exactly
  like the main dispatcher — otherwise the close is refused and the branch
  (with its subprocess and worktree) stays open."""
  from nemo.commands import fork_thread_command
  for text in ("/fork --isolated close", "/fork --safe close",
               "/fork --fresh close", "/consult --fresh close",
               "/consult --clean close"):
    assert fork_thread_command(text) == ("close", ""), text
  # `/consult` does NOT absorb /fork-only spellings (they stay prompt text),
  # so this is not a close — it falls through and is refused as an attempt
  # to open a branch from inside one.
  assert fork_thread_command("/consult --unsafe close") == ("refuse", "consult")


def test_control_the_old_branch_router_refuses_the_close():
  """Permanent control: the pre-fix branch router, replayed with the REAL
  primitives — the raw rest is compared to "close", so the command is
  refused instead of closing the branch it was meant to end. The production
  order is pinned structurally by
  `test_the_close_check_runs_after_flag_stripping`."""
  import re as _re
  m = _re.match(r"^/([A-Za-z][A-Za-z-]*)(?:\s+(.*))?$",
                "/fork --isolated close", _re.DOTALL)
  name = m.group(1).lower()
  rest = (m.group(2) or "").strip()
  # OLD router: no flag stripping before the comparison.
  assert not (name in ("fork", "consult") and rest.lower() == "close")
  assert name in commands._MAIN_ONLY_COMMANDS
  assert ("refuse", name) == ("refuse", "fork")
  # Plain prose and unknown slash text are prompts, not commands.
  assert fork_thread_command("please fix the typo") is None
  assert fork_thread_command("/api/users is broken") is None


def test_fork_refusal_names_what_does_work():
  from nemo.commands import fork_refusal
  msg = fork_refusal("model")
  assert "`/model`" in msg and "main chat" in msg
  assert "/fork close" in msg and "/esc" in msg and "/clear" in msg


def test_close_outside_a_branch_never_claims_the_branch_already_ended():
  """A non-empty thread_id is NOT evidence of a dead branch: topic-mode chats
  stamp EVERY message with a thread id, so `/fork close` typed at the top
  level of a topic group would be told "this branch has already ended".
  (Control for the old wording: keying on thread_id did exactly that.) The
  text must instead be true in both cases — main chat and a gone branch."""
  from nemo.commands import close_outside_branch_text
  for tid in ("", "omt_1"):
    text = close_outside_branch_text(tid)
    assert "already ended" not in text
    assert "No branch is open here" in text
    assert "git branch" in text
    assert "inside that branch's own thread" in text


def test_model_show_emits_picker_action():
  """Bare `/model` returns the picker action code — the main loop turns
  this into an interactive dropdown card. Old behaviour (text listing)
  is preserved as a fallback inside the picker handler."""
  handled, resp = try_dispatch("/model", _ctx())
  assert handled
  assert resp == "__model_picker__"


def test_model_picker_is_inline_safe():
  """The picker card is purely UI — no SDK restart required, so it must
  flow through the inline-safe path (mid-turn invocation also works)."""
  assert is_inline_safe("__model_picker__") is True
  assert is_inline_safe("__model_picker__:opus") is True


def test_model_text_is_a_filter_not_a_selection():
  """Text after `/model` narrows the picker — it never switches on its
  own. Even a full model slug must come back as a filtered picker, so
  the switch can only happen through the Submit action."""
  for arg in ("sonnet", "claude-sonnet-4-6", "sonet"):
    handled, resp = try_dispatch(f"/model {arg}", _ctx())
    assert handled
    assert resp == f"__model_picker__:{arg}", resp


def test_an_internal_model_message_is_a_selection():
  """The picker's Submit handler synthesises an internal `/model <name>`
  (``internal=True``); that one really is a selection, because it names a
  model the user just clicked."""
  handled, resp = try_dispatch("/model sonnet", _ctx(), internal=True)
  assert handled
  assert resp == "__model__:sonnet"


def test_internal_unknown_model_is_rejected():
  """An internal selection still validates against the agent's catalog —
  a stale picker submitted after an /agent switch must not reach the
  switch path."""
  ctx = _ctx()
  ctx.agent = "codex"
  from nemo.agent_factory import ModelCatalog
  with patch(
    "nemo.agent_factory.query_codex_model_catalog",
    return_value=ModelCatalog(visible=("gpt-5.5",)),
  ):
    handled, resp = try_dispatch(
      "/model claude-sonnet-4-6", ctx, internal=True)
  assert handled
  assert resp is not None and not resp.startswith("__model__:")
  assert "Unknown model" in resp
  assert "Run `/model`" in resp
  assert "gpt-5.5" not in resp


def test_agent_show_emits_picker_action():
  """Bare `/agent` returns the picker action code — the main loop turns
  this into an interactive dropdown card (mirrors `/model` no-arg)."""
  ctx = _ctx()
  ctx.agent = "claude"
  ctx.model = "claude-opus-4-7"
  handled, resp = try_dispatch("/agent", ctx)
  assert handled
  assert resp == "__agent_picker__"


def test_agent_picker_is_inline_safe():
  """The picker card is purely UI — sending it during an active turn is
  fine; only the form-submit triggers a switch (which IS NEEDS_SDK)."""
  assert is_inline_safe("__agent_picker__") is True


def test_agent_switch_emits_action_with_default_model():
  ctx = _ctx()
  ctx.agent = "claude"
  handled, resp = try_dispatch("/agent codex", ctx)
  assert handled
  assert resp == "__agent__:codex:default"


def test_agent_same_as_current_is_noop_message():
  ctx = _ctx()
  ctx.agent = "codex"
  handled, resp = try_dispatch("/agent codex", ctx)
  assert handled
  # No action code — just a message; main loop won't tear down the
  # agent for a no-op switch.
  assert resp is not None
  assert not resp.startswith("__")
  assert "Already" in resp


def test_agent_unknown_name_rejected():
  ctx = _ctx()
  handled, resp = try_dispatch("/agent gpt-nonexistent", ctx)
  assert handled
  assert resp is not None and not resp.startswith("__")
  assert "Unknown agent" in resp
  # Help points at the valid set.
  assert "claude" in resp


def test_agent_switch_to_claude_cli_accepted():
  ctx = _ctx()
  ctx.agent = "claude"
  handled, resp = try_dispatch("/agent claude-cli", ctx)
  assert handled
  assert resp is not None and resp.startswith("__agent__:claude-cli:")


def test_agent_action_code_marked_needs_sdk():
  # Agent switch tears down the SDK adapter, so it must be in the
  # _NEEDS_SDK guard list — otherwise the loop would try to handle it
  # mid-turn.
  assert is_inline_safe("__agent__:codex:gpt-5.5") is False


def test_version_command_reports_all_agent_runtimes(monkeypatch):
  from nemo.claude_agent import ClaudeCliSelection
  from nemo.commands import format_version_report
  from nemo.version import VersionInfo

  monkeypatch.setattr(
    "nemo.claude_agent.resolve_claude_cli",
    lambda: ClaudeCliSelection("/sdk/_bundled/claude", (2, 1, 91), "SDK bundle"),
  )
  with __import__("unittest").mock.patch(
      "nemo.commands.nemo_version_info",
      return_value=VersionInfo(
        version="0.4.17",
        source="source checkout",
        path="/repo/nemo",
        metadata_version="0.4.0",
      ),
  ), __import__("unittest").mock.patch(
      "nemo.commands._package_version",
      side_effect=lambda name: {
        "claude-agent-sdk": "0.1.55",
      }[name],
  ), __import__("unittest").mock.patch(
      "nemo.commands._cli_version",
      side_effect=lambda name: f"{name} cli 1.2.3",
  ), __import__("unittest").mock.patch(
      "nemo.commands._sidecar_dependency_version",
      side_effect=lambda _path, dep: {
        "@opencode-ai/sdk": "^1.4.7",
      }[dep],
  ):
    handled, command = try_dispatch("/version", _ctx())
    resp = format_version_report()

  assert handled
  assert command == "__version__"
  assert is_inline_safe(command)
  assert "Nemo" in resp and "0.4.17" in resp
  assert "source checkout" in resp and "/repo/nemo" in resp
  assert "metadata `0.4.0`" in resp
  assert "SDK-selected CLI `2.1.91` (SDK bundle, `/sdk/_bundled/claude`)" in resp
  assert "SDK `0.1.55`" in resp and "Claude CLI mode: PATH `claude cli 1.2.3`" in resp
  assert "Codex App Server: PATH CLI" in resp and "codex cli 1.2.3" in resp
  assert "OpenCode" in resp and "^1.4.7" in resp


def test_pid_command_reports_current_process_id():
  handled, resp = try_dispatch("/pid", _ctx())
  assert handled
  assert resp == f"Nemo PID: `{os.getpid()}`"
  assert is_inline_safe(resp)


def test_model_text_for_codex_filters_the_picker():
  """A non-codex model name is now just a filter string — the picker for
  codex will find no match and say so, instead of a pre-validation error
  at dispatch time."""
  ctx = _ctx()
  ctx.agent = "codex"
  handled, resp = try_dispatch("/model claude-sonnet-4-6", ctx)
  assert handled
  assert resp == "__model_picker__:claude-sonnet-4-6"


def test_model_catalog_for_codex_uses_live_models():
  """Codex model listing comes from `codex debug models`, not a static Nemo list."""
  from nemo.agent_factory import ModelCatalog, model_catalog_for_agent
  with patch(
    "nemo.agent_factory.query_codex_model_catalog",
    return_value=ModelCatalog(
      visible=("gpt-5.5", "gpt-5.3-codex-spark"),
      hidden=("gpt-5-hidden",),
      note="Dynamic models from `codex debug models`.",
    ),
  ):
    catalog = model_catalog_for_agent("codex")
  assert catalog.visible[:3] == ("default", "gpt-5.5", "gpt-5.3-codex-spark")
  assert catalog.hidden == ("gpt-5-hidden",)
  assert "codex debug models" in catalog.note


def test_model_catalog_for_opencode_includes_the_config_default_note():
  from nemo.agent_factory import model_catalog_for_agent
  with patch(
      "nemo.opencode_agent.query_opencode_model_catalog_data",
      return_value=(("anthropic/claude-sonnet-4-5",), "Config default: `anthropic/claude-sonnet-4-5`."),
  ):
    catalog = model_catalog_for_agent("opencode")
    assert "anthropic/claude-sonnet-4-5" in catalog.visible
    assert "Config default: `anthropic/claude-sonnet-4-5`." in catalog.note


def test_model_switch_for_opencode_accepts_provider_slug_model():
  ctx = _ctx()
  ctx.agent = "opencode"
  with patch(
      "nemo.opencode_agent.query_opencode_model_catalog_data",
      return_value=(("anthropic/claude-sonnet-4-5",), "note"),
  ):
    handled, resp = try_dispatch("/model anthropic/claude-sonnet-4-5", ctx)
    assert handled
    # A provider/model slug is just a filter now — the switch happens on
    # Submit, and an internal selection still validates compatibility.
    assert resp == "__model_picker__:anthropic/claude-sonnet-4-5"
    handled, resp = try_dispatch(
      "/model anthropic/claude-sonnet-4-5", ctx, internal=True)
    assert resp == "__model__:anthropic/claude-sonnet-4-5"


def test_esc():
  handled, resp = try_dispatch("/esc", _ctx())
  assert handled
  assert resp == "__esc__"


def test_esc_with_follow_up_text():
  handled, resp = try_dispatch("/esc fix the bug", _ctx())
  assert handled
  assert resp == "__esc__:fix the bug"


def test_esc_with_follow_up_preserves_case():
  handled, resp = try_dispatch("/esc Use TypeScript", _ctx())
  assert handled
  assert resp == "__esc__:Use TypeScript"


def test_esc_with_follow_up_not_inline_safe():
  # /esc <text> must NOT run as an inline command — it needs SDK restart
  # (cancel current turn then re-queue the follow-up text).
  from nemo.commands import is_inline_safe
  _, resp = try_dispatch("/esc do something", _ctx())
  assert not is_inline_safe(resp)


def test_queue_with_follow_up_text():
  handled, resp = try_dispatch("/queue Use TypeScript", _ctx())
  assert handled
  assert resp == "__queue__:Use TypeScript"


def test_queue_without_text_shows_usage():
  handled, resp = try_dispatch("/queue", _ctx())
  assert handled
  assert "Usage: `/queue <message>`" in resp


def test_queue_with_follow_up_not_inline_safe():
  from nemo.commands import is_inline_safe
  _, resp = try_dispatch("/queue do something later", _ctx())
  assert not is_inline_safe(resp)


def test_cd_valid(tmp_path):
  handled, resp = try_dispatch(f"/cd {tmp_path}", _ctx())
  assert handled
  assert "__cd__:" in resp


def test_cd_invalid():
  handled, resp = try_dispatch("/cd /nonexistent/dir", _ctx())
  assert handled
  assert "not found" in resp


def test_ping():
  ctx = _ctx()
  ctx.msg_count = 5
  ctx.total_cost = 1.23
  handled, resp = try_dispatch("/ping", ctx)
  assert handled
  assert "Pong" in resp
  assert "opus" in resp


def test_cost():
  ctx = _ctx()
  ctx.total_cost = 0.5
  handled, resp = try_dispatch("/cost", ctx)
  assert handled
  assert "$0.5" in resp


def test_usage():
  handled, resp = try_dispatch("/usage", _ctx())
  assert handled
  assert "usage" in resp.lower()


def test_usage_for_opencode():
  ctx = _ctx()
  ctx.agent = "opencode"
  handled, resp = try_dispatch("/usage", ctx)
  assert handled
  assert "opencode stats" in resp


def test_tokens_unknown_before_first_snapshot():
  handled, resp = try_dispatch("/tokens", _ctx())
  assert handled
  assert resp is not None
  assert "unknown" in resp.lower()
  assert "Run one turn first" in resp
  assert is_inline_safe(resp)


def test_tokens_reports_last_usage_snapshot():
  ctx = _ctx()
  ctx.record_context_usage({
    "input_tokens": 12345,
    "output_tokens": 678,
    "cached_input_tokens": 1000,
    "context_window": 200000,
  }, updated_at=0)

  handled, resp = try_dispatch("/tokens", ctx)

  assert handled
  assert resp is not None
  assert "12,345 tokens" in resp
  assert "200,000 tokens (6.2%)" in resp
  assert "Last output: 678" in resp
  assert "Cached input: 1,000" in resp
  assert "last completed turn" in resp
  assert is_inline_safe(resp)


def test_tokens_reads_canonical_cache_read_key():
  # The canonical schema (turn.canonical_usage) reports cache reads under
  # cache_read_input_tokens; /context must read that, not just the legacy key.
  ctx = _ctx()
  ctx.record_context_usage({
    "input_tokens": 800,
    "cache_read_input_tokens": 1200,
    "cache_creation_input_tokens": 0,
    "output_tokens": 90,
    "total_tokens": 2090,
  }, updated_at=0)

  handled, resp = try_dispatch("/tokens", ctx)

  assert handled
  assert resp is not None
  assert "2,090 tokens" in resp  # current = total_tokens (per-turn footprint)
  assert "Cached input: 1,200" in resp
  assert "Last output: 90" in resp
  assert is_inline_safe(resp)


def test_tokens_prefers_total_tokens_when_present():
  ctx = _ctx()
  ctx.record_context_usage({
    "input_tokens": 1000,
    "total_tokens": 2345,
    "context_window": 10000,
  }, updated_at=0)

  handled, resp = try_dispatch("/tokens", ctx)

  assert handled
  assert resp is not None
  assert "2,345 tokens" in resp
  assert "10,000 tokens (23.4%)" in resp


def test_tokens_reports_last_compact_snapshot():
  ctx = _ctx()
  ctx.record_compact(180000, 42000, updated_at=0)

  handled, resp = try_dispatch("/tokens", ctx)

  assert handled
  assert resp is not None
  assert "Last compact: 180,000" in resp
  assert "42,000" in resp


def test_tokens_clear_resets_snapshots():
  ctx = _ctx()
  ctx.record_context_usage({"input_tokens": 100}, updated_at=0)
  ctx.record_compact(200, 50, updated_at=0)

  ctx.clear_context_usage()
  handled, resp = try_dispatch("/tokens", ctx)

  assert handled
  assert resp is not None
  assert "unknown" in resp.lower()
  assert "Last compact" not in resp


def test_context_slash_is_not_nemo_command():
  handled, resp = try_dispatch("/context", _ctx())
  assert not handled
  assert resp is None


def test_help():
  handled, resp = try_dispatch("/help", _ctx())
  assert handled
  assert "Commands" in resp
  assert "/tokens" in resp
  assert "/context" not in resp


def _help_branch_cells(resp: str) -> dict[str, str]:
  """`command name -> In branch cell`, parsed from the help table."""
  cells = {}
  for line in resp.splitlines():
    if not line.startswith("| `"):
      continue
    parts = line.split("|")
    name = parts[1].strip().strip("`").split()[0].lstrip("/")
    cells[name] = parts[-2].strip()
  return cells


def test_help_marks_which_commands_a_branch_thread_accepts():
  """Every row carries an "In branch" cell: /fork and /consult threads
  refuse all main-chat commands, so the help must say so instead of letting
  the user discover it by typing one there."""
  _, resp = try_dispatch("/help", _ctx())
  assert "| Command | Description | In branch |" in resp
  cells = _help_branch_cells(resp)
  assert cells["esc"] == "✅"
  assert cells["help"] == "✅"
  assert cells["clear"] == "✅"
  assert cells["model"] == "❌"
  assert cells["session"] == "❌"
  assert cells["fork"] == "✅ `/fork merge`, `/fork close`"
  assert cells["consult"] == "✅ `/consult close`"


def test_help_branch_cells_agree_with_the_branch_router():
  """The marker is derived from _MAIN_ONLY_COMMANDS, not hand-written: for
  every row, ✅ must mean the branch accepts it and ❌ the branch refuses
  it. This pins the two to the same source so they cannot drift apart."""
  _, resp = try_dispatch("/help", _ctx())
  for name, cell in _help_branch_cells(resp).items():
    if name in ("fork", "consult"):
      # The bare command is refused inside a branch (no nesting); only the
      # `close` form is accepted, which is exactly what the cell says.
      assert cell.startswith("✅"), name
      assert fork_thread_command(f"/{name}") == ("refuse", name)
      continue
    routed = fork_thread_command(f"/{name}")
    if routed is None or routed[0] in ("esc", "help", "clear", "diff"):
      assert cell == "✅", f"{name} is accepted but marked {cell}"
    else:
      assert routed == ("refuse", name), name
      assert cell == "❌", f"{name} is refused but marked {cell}"


def test_autoapprove_on():
  handled, resp = try_dispatch("/autoapprove on", _ctx())
  assert handled
  assert resp == "__autoapprove__:on"


def test_autoapprove_slash_on():
  handled, resp = try_dispatch("/autoapprove on", _ctx())
  assert handled
  assert resp == "__autoapprove__:on"


def test_autoapprove_off():
  handled, resp = try_dispatch("/autoapprove off", _ctx())
  assert handled
  assert resp == "__autoapprove__:off"


def test_autoapprove_toggle():
  handled, resp = try_dispatch("/autoapprove", _ctx())
  assert handled
  assert resp == "__autoapprove_toggle__"


def test_autoesc_on():
  handled, resp = try_dispatch("/autoesc on", _ctx())
  assert handled
  assert resp == "__autoesc__:on"


def test_autoesc_slash_on():
  handled, resp = try_dispatch("/autoesc on", _ctx())
  assert handled
  assert resp == "__autoesc__:on"


def test_autoesc_off():
  handled, resp = try_dispatch("/autoesc off", _ctx())
  assert handled
  assert resp == "__autoesc__:off"


def test_autoesc_toggle():
  handled, resp = try_dispatch("/autoesc", _ctx())
  assert handled
  assert resp == "__autoesc_toggle__"


def test_exit():
  handled, resp = try_dispatch("/exit", _ctx())
  assert handled
  assert resp == "__exit__"


def test_dissolve():
  handled, resp = try_dispatch("/dissolve", _ctx())
  assert handled
  assert resp == "__dissolve__"


def test_dissolve_plain():
  handled, resp = try_dispatch("dissolve", _ctx())
  assert not handled
  assert resp is None


def test_not_a_command():
  handled, resp = try_dispatch("hello world", _ctx())
  assert not handled
  assert resp is None


def test_greedy_model_no_match():
  """'model trains are cool' should NOT match the /model command."""
  handled, resp = try_dispatch("model trains are cool", _ctx())
  assert not handled
  assert resp is None


def test_greedy_cd_no_match():
  """'cd collections on sale' should NOT match the /cd command."""
  handled, resp = try_dispatch("cd collections on sale", _ctx())
  assert not handled
  assert resp is None


def test_slash_model_matches():
  """/model sonnet IS a valid command — text after it filters the picker."""
  handled, resp = try_dispatch("/model sonnet", _ctx())
  assert handled
  assert resp == "__model_picker__:sonnet"


def test_slash_cd_matches(tmp_path):
  """/cd /tmp IS a valid command."""
  handled, resp = try_dispatch(f"/cd {tmp_path}", _ctx())
  assert handled
  assert "__cd__:" in resp


# ---------------------------------------------------------------------------
# /norm commands
# ---------------------------------------------------------------------------

def test_norm_add():
  handled, resp = try_dispatch("/norm add brevity Keep it short", _ctx())
  assert handled
  assert resp == "__norm_add__:brevity:Keep it short"


def test_norm_remove():
  handled, resp = try_dispatch("/norm remove brevity", _ctx())
  assert handled
  assert resp == "__norm_remove__:brevity"


def test_norm_list():
  handled, resp = try_dispatch("/norm list", _ctx())
  assert handled
  assert resp == "__norm_list__"


def test_norm_help():
  handled, resp = try_dispatch("/norm", _ctx())
  assert handled
  assert "Norm Commands" in resp


def test_norm_help_unknown_sub():
  handled, resp = try_dispatch("/norm unknown", _ctx())
  assert handled
  assert "Norm Commands" in resp


# ---------------------------------------------------------------------------
# /diag command
# ---------------------------------------------------------------------------

def test_diag():
  handled, resp = try_dispatch("/diag", _ctx())
  assert handled
  assert resp == "__diag__"


def test_diag_bare():
  handled, resp = try_dispatch("diag", _ctx())
  assert not handled
  assert resp is None


# ---------------------------------------------------------------------------
# /name command
# ---------------------------------------------------------------------------

def test_name_rename():
  handled, resp = try_dispatch("/name My Project", _ctx())
  assert handled
  assert resp == "__name__:My Project"


def test_name_single_word():
  handled, resp = try_dispatch("/name foo", _ctx())
  assert handled
  assert resp == "__name__:foo"


def test_name_empty_shows_usage():
  handled, resp = try_dispatch("/name", _ctx())
  assert handled
  assert "Usage" in resp


def test_name_whitespace_only_shows_usage():
  handled, resp = try_dispatch("/name   ", _ctx())
  assert handled
  assert "Usage" in resp


# ---------------------------------------------------------------------------
# /mention command
# ---------------------------------------------------------------------------

def test_mention_toggle():
  handled, resp = try_dispatch("/mention", _ctx())
  assert handled
  assert resp == "__mention_toggle__"


def test_mention_on():
  handled, resp = try_dispatch("/mention on", _ctx())
  assert handled
  assert resp == "__mention__:on"


def test_mention_off():
  handled, resp = try_dispatch("/mention off", _ctx())
  assert handled
  assert resp == "__mention__:off"


def test_mention_in_help():
  handled, resp = try_dispatch("/help", _ctx())
  assert handled
  assert "mention" in resp.lower()


# ---------------------------------------------------------------------------
# is_inline_safe — classify commands for during-turn execution
# ---------------------------------------------------------------------------

def test_inline_safe_ping():
  _, resp = try_dispatch("/ping", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_cost():
  _, resp = try_dispatch("/cost", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_help():
  _, resp = try_dispatch("/help", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_mention():
  _, resp = try_dispatch("/mention on", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_autoapprove():
  _, resp = try_dispatch("/autoapprove on", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_autoesc():
  _, resp = try_dispatch("/autoesc on", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_norm():
  _, resp = try_dispatch("/norm list", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_diag():
  _, resp = try_dispatch("/diag", _ctx())
  assert is_inline_safe(resp)


def test_inline_safe_name():
  _, resp = try_dispatch("/name New Group", _ctx())
  assert is_inline_safe(resp)
  assert resp == "__name__:New Group"


def test_not_inline_safe_clear():
  _, resp = try_dispatch("/clear", _ctx())
  assert not is_inline_safe(resp)


def test_model_picker_is_inline_safe_but_a_selection_is_not():
  """The picker (filtered or not) is pure UI and may be sent mid-turn;
  the actual selection it synthesises on Submit needs the SDK restart."""
  _, resp = try_dispatch("/model sonnet", _ctx())
  assert is_inline_safe(resp)
  _, resp = try_dispatch("/model sonnet", _ctx(), internal=True)
  assert not is_inline_safe(resp)


def test_not_inline_safe_cd(tmp_path):
  _, resp = try_dispatch(f"/cd {tmp_path}", _ctx())
  assert not is_inline_safe(resp)


def test_not_inline_safe_esc():
  _, resp = try_dispatch("/esc", _ctx())
  assert not is_inline_safe(resp)


def test_not_inline_safe_none():
  assert not is_inline_safe(None)


# ---------------------------------------------------------------------------
# /effort command
# ---------------------------------------------------------------------------

def test_effort_opens_picker():
  assert try_dispatch("/effort", _ctx()) == (True, "__effort_picker__:")


def test_effort_text_filters_without_selecting():
  for value in ("low", "xhigh", "Max", "default", "unknown"):
    handled, response = try_dispatch(f"/effort {value}", _ctx())
    assert handled
    assert response == f"__effort_picker__:{value}"
    assert is_inline_safe(response)


def _ctx_agent(agent):
  ctx = AgentContext(model="opus", project_dir="/tmp/test", start_time=0)
  ctx.agent = agent
  return ctx


def test_compact_forwards_only_for_claude_cli():
  handled, resp = try_dispatch("/compact", _ctx_agent("claude-cli"))
  assert handled and resp == "__forward__:/compact"
  # The SDK `claude` agent runs its CLI in-process and recognises /compact
  # natively when it arrives verbatim as a prompt: the host must let it
  # through (and the main loop supplies the exact command line).
  handled, resp = try_dispatch("/compact", _ctx_agent("claude"))
  assert handled is False and resp is None
  assert commands.native_prompt_command("/compact", "claude") == "/compact"
  # Other agents have no native compaction: handled, static refusal message.
  handled, resp = try_dispatch("/compact", _ctx_agent("codex"))
  assert handled and resp is not None and "__forward__" not in resp
  assert commands.native_prompt_command("/compact", "codex") is None


def test_control_without_the_native_passthrough_claude_compact_is_refused():
  """Permanent control: without the native-passthrough seam, `/compact` on
  the SDK `claude` agent falls back to the old static refusal."""
  with unittest.mock.patch.object(
      commands, "_supports_native_prompt_command", return_value=False):
    handled, resp = try_dispatch("/compact", _ctx_agent("claude"))
    assert commands.native_prompt_command("/compact", "claude") is None
  assert handled and resp is not None and "__forward__" not in resp


def test_usage_forwards_for_claude_cli_else_static():
  handled, resp = try_dispatch("/usage", _ctx_agent("claude-cli"))
  assert handled and resp == "__forward__:/usage"
  handled, resp = try_dispatch("/usage", _ctx_agent("claude"))
  assert handled and resp is not None and "claude.ai/settings/usage" in resp


def test_every_session_affecting_main_command_is_refused_in_a_branch():
  """`/compact`, `/undo` and `/undoclear` act on the MAIN session id; left
  out of the refusal list they reach the branch model as prose and get
  answered with no effect (the failure the list exists to prevent).
  `/clear` is the deliberate exception: the branch implements it against its
  OWN session (see test_fork_thread_command_classification), so it must not
  be refused — but it must never fall through to plain prose either."""
  from nemo.commands import fork_thread_command
  for name in ("compact", "undo", "undoclear", "undo-clear"):
    assert fork_thread_command(f"/{name}") == ("refuse", name)
  assert fork_thread_command("/clear") == ("clear", "")


# --------------------------------------------------------------------------
# /forks — list this chat's branches
# --------------------------------------------------------------------------

def test_forks_lists_the_branches():
  for text in ("/forks", "/forks ", "  /FORKS"):
    handled, resp = try_dispatch(text, _ctx())
    assert handled, text
    assert resp == "__forks__", f"{text!r} → {resp!r}"


def test_forks_is_inline_safe_and_needs_no_sdk():
  assert is_inline_safe("__forks__")


def test_forks_does_not_compete_with_fork():
  """`/forks` is a DIFFERENT command: `^/fork(?:\\s+(.+))?$` cannot match it,
  so a plural never opens a branch whose prompt is "s"."""
  handled, resp = try_dispatch("/fork investigate the auth flow", _ctx())
  assert handled and resp.endswith(":investigate the auth flow"), resp
  assert try_dispatch("/forks", _ctx())[1] == "__forks__"


def test_the_forks_token_is_not_a_fork_dispatch_token():
  """`__forks__` must not be swallowed by the `startswith` fork-dispatch branch
  (its prefixes all end in `:`, which is what keeps it out)."""
  assert not any("__forks__".startswith(p)
                 for p in commands.FORK_DISPATCH_PREFIXES)


def test_forks_is_refused_inside_a_branch_and_marked_so_in_help():
  assert fork_thread_command("/forks") == ("refuse", "forks")
  assert commands.branch_usage("/forks") == "❌"
  _, help_text = try_dispatch("/help", _ctx())
  assert "`/forks`" in help_text


def test_control_without_the_forks_row_the_help_omits_the_command():
  """Permanent control: the /help table is the only discoverable list of
  commands, so a /forks missing from it is undiscoverable by construction."""
  real = commands._MAIN_ONLY_COMMANDS
  with patch.object(commands, "_MAIN_ONLY_COMMANDS",
                    frozenset(real - {"forks"})):
    _, help_text = try_dispatch("/help", _ctx())
    assert commands.branch_usage("/forks") == "✅"   # would render as prompt
  _, real_text = try_dispatch("/help", _ctx())
  assert "`/forks`" in real_text


def test_change_command_is_local_and_inline_safe():
  assert try_dispatch("/CHANGE", _ctx()) == (True, "__diff__")
  assert commands.is_inline_safe("__diff__")
  assert commands.fork_thread_command("/change") == ("diff", "")
  assert try_dispatch("/change --output=file", _ctx()) == (True, "Usage: `/change`")
  assert not try_dispatch("/changes", _ctx())[0]
  for help_text in (try_dispatch("/help", _ctx())[1], commands.FORK_THREAD_HELP):
    assert "/change" in help_text
    assert "/diff" not in help_text


def test_diff_is_available_to_agents_in_main_and_fork():
  for text in ("/diff", "/DIFF", "/diff --stat"):
    assert try_dispatch(text, _ctx()) == (False, None)
    assert fork_thread_command(text) is None


def test_control_old_change_command_name_intercepts_agent_diff():
  with patch.object(commands, "_CHANGE_COMMAND", "/diff"):
    assert try_dispatch("/diff", _ctx()) == (True, "__diff__")
    assert fork_thread_command("/diff") == ("diff", "")
