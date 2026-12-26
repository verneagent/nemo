"""Tests for nemo.cards — card builders and tool summary."""

import json
import logging
from unittest import mock

import pytest

from nemo.cards import (
  ToolRecord, ThinkingStep, build_turn_card, build_card, build_markdown_card,
  build_form_select, build_form_input, build_ask_user_question_card,
  build_model_picker_card, build_model_switched_card, build_shell_card,
  build_agent_picker_card, build_agent_switched_card,
  build_session_picker_card, build_session_recalled_card,
  tool_use_summary, monitor_cadence, _elapsed_title, _elapsed_text,
  _usage_text,
  _collapsible_thinking, _render_tool_lines,
  build_entity_working_card, build_stale_card,
  entity_status_content, entity_compact_content, entity_answer_content,
  thinking_preview,
  entity_step_element, entity_step_id, entity_timeline_children,
  ANSWER_ELEMENT_ID, STATUS_ELEMENT_ID, TIMELINE_ELEMENT_ID,
  COMPACT_ELEMENT_ID,
  LARK_CARD_BYTE_LIMIT, TIMELINE_CHAR_BUDGET, MAX_CHARTS_PER_CARD,
  MAX_CARD_ELEMENTS,
  card_content_bytes, is_card_oversized, timeline_overflows,
  is_done_card, _DONE_FOOTER_RE,
  render_timeline_markdown, rich_elements,
)
from nemo.channel import AnsweredQuestion, PendingQuestion


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def test_elapsed_title_escalation():
  assert _elapsed_title(0) == "Working..."
  assert _elapsed_title(19) == "Working..."
  assert _elapsed_title(20) == "Working hard..."
  assert _elapsed_title(90) == "Working incredibly hard..."
  assert _elapsed_title(120) == "Working unreasonably hard..."


def test_elapsed_text():
  assert _elapsed_text(30) == "30s"
  assert _elapsed_text(90) == "1m 30s"


def test_usage_text():
  assert _usage_text({}) == ""
  # The four disjoint buckets — i / cr / cw / o — separated by " · ".
  # No "total" segment: the four are disjoint per Anthropic's contract, so
  # their sum is just arithmetic and not informative on its own.
  assert _usage_text({
    "input_tokens": 1000,
    "cache_read_input_tokens": 200,
    "cache_creation_input_tokens": 50,
    "output_tokens": 80,
    "total_tokens": 1330,
  }) == "i 1,000 · cr 200 · cw 50 · o 80"
  # cw is omitted when zero (Codex never has it) — the other fields stay so
  # the layout is predictable across adapters.
  assert _usage_text({"input_tokens": 1000, "output_tokens": 200}) == (
    "i 1,000 · cr 0 · o 200"
  )


def test_shell_card_running_has_abort_button():
  card = build_shell_card(
    "running",
    job_id="job123",
    command="echo hi",
    cwd="/tmp/project",
    elapsed=1,
    inject_context=True,
    chat_id="oc_test",
  )
  elements = card["body"]["elements"]
  button_row = elements[-1]
  button = button_row["columns"][0]["elements"][0]
  assert button["text"]["content"] == "Abort"
  assert button["value"]["action"] == "shell_abort"
  assert button["value"]["job_id"] == "job123"


def test_shell_card_done_removes_abort_button():
  card = build_shell_card(
    "done",
    job_id="job123",
    command="echo hi",
    cwd="/tmp/project",
    elapsed=1,
    inject_context=True,
    chat_id="oc_test",
    exit_code=0,
    stdout="hi\n",
  )
  assert "Shell done" == card["header"]["title"]["content"]
  assert all(el.get("tag") != "column_set" for el in card["body"]["elements"])


# ---------------------------------------------------------------------------
# tool_use_summary
# ---------------------------------------------------------------------------

def test_tool_summary_bash():
  assert tool_use_summary("Bash", {"command": "ls -la"}) == "Bash: ls -la"
  assert tool_use_summary("Bash", {"description": "List files"}) == "Bash: List files"


def test_tool_summary_edit():
  assert tool_use_summary("Edit", {"file_path": "/a/b/main.py"}) == "Edit: main.py"
  assert tool_use_summary("Write", {"file_path": "/a/b/out.txt"}) == "Write: out.txt"


def test_tool_summary_read():
  assert tool_use_summary("Read", {"file_path": "/x/config.py"}) == "Read: config.py"


def test_tool_summary_grep():
  assert tool_use_summary("Grep", {"pattern": "TODO"}) == "Grep: TODO"
  assert tool_use_summary("Glob", {"pattern": "**/*.py"}) == "Glob: **/*.py"


def test_tool_summary_agent():
  assert tool_use_summary("Agent", {"description": "search code"}) == "Agent: search code"
  assert tool_use_summary("Agent", {}) == "Agent"


def test_tool_summary_unknown():
  assert tool_use_summary("CustomTool", {}) == "CustomTool"


# ---------------------------------------------------------------------------
# ThinkingStep & _collapsible_thinking
# ---------------------------------------------------------------------------


def _panel_content(panel):
  """Join all markdown element contents; use '---' for hr elements."""
  parts = []
  for el in panel["elements"]:
    if el["tag"] == "hr":
      parts.append("---")
    else:
      parts.append(el.get("content", ""))
  return "\n".join(parts)


def test_collapsible_thinking_mixed():
  steps = [
    ThinkingStep("answer", "Let me check..."),
    ThinkingStep("tool", "Read: main.py"),
    ThinkingStep("answer", "Found the issue"),
    ThinkingStep("tool", "Edit: main.py"),
  ]
  panel = _collapsible_thinking(steps)
  assert panel["tag"] == "collapsible_panel"
  # Header shows group count (2 texts = 2 groups), not total step count
  assert panel["header"]["title"]["content"] == "Thinking (2)"
  content = _panel_content(panel)
  assert "Let me check..." in content
  assert "Read:" in content
  assert "main.py" in content
  assert "Found the issue" in content
  assert "Edit:" in content


def test_collapsible_thinking_groups_consecutive_tools():
  """When tools exceed limit, only last 5 are kept (still coalesced)."""
  # 7 grep tools, limit is 5, so 2 dropped + 5 kept (all same type → 1 line)
  steps = [ThinkingStep("tool", f"Grep: pattern{i}") for i in range(7)]
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  assert content.count("Grep:") == 1
  # First 2 patterns dropped (pattern0, pattern1)
  assert "pattern0" not in content
  assert "pattern1" not in content
  assert "pattern6" in content
  # Indicator for dropped tools
  assert "+2 earlier" in content


def test_collapsible_thinking_separates_different_tool_types():
  """Different tool types should not be grouped together."""
  steps = [
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("tool", "Read: b.py"),
    ThinkingStep("tool", "Grep: foo"),
    ThinkingStep("tool", "Read: c.py"),
  ]
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  assert content.count("Read:") == 2  # two separate Read groups
  assert content.count("Grep:") == 1


def test_collapsible_thinking_limits_tools_per_group_to_5():
  """Each group shows at most 5 tool calls; older ones get 'N earlier'."""
  steps = [ThinkingStep("answer", "Doing stuff")]
  # 8 different tool types so coalescing doesn't merge them
  steps.extend([
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("tool", "Grep: foo"),
    ThinkingStep("tool", "Bash: ls"),
    ThinkingStep("tool", "Edit: b.py"),
    ThinkingStep("tool", "Read: c.py"),
    ThinkingStep("tool", "Grep: bar"),
    ThinkingStep("tool", "Bash: pwd"),
    ThinkingStep("tool", "Edit: d.py"),
  ])
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  # Indicator for 3 dropped (8 - 5 = 3)
  assert "+3 earlier" in content
  # First 3 tools dropped
  assert "a.py" not in content
  assert "foo" not in content
  assert " ls" not in content  # leading space to avoid "tool calls"
  # Last 5 kept
  assert "b.py" in content
  assert "c.py" in content
  assert "bar" in content
  assert "pwd" in content
  assert "d.py" in content


def test_collapsible_thinking_group_count_in_header():
  """Header shows number of groups (text-initiated)."""
  steps = [
    ThinkingStep("answer", "Step 1"),
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("answer", "Step 2"),
    ThinkingStep("tool", "Read: b.py"),
    ThinkingStep("answer", "Step 3"),
  ]
  panel = _collapsible_thinking(steps)
  assert panel["header"]["title"]["content"] == "Thinking (3)"


def test_collapsible_thinking_leading_tool_group():
  """If no leading text, the first tool-only group still counts as 1."""
  steps = [
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("answer", "After tool"),
    ThinkingStep("tool", "Edit: a.py"),
  ]
  panel = _collapsible_thinking(steps)
  assert panel["header"]["title"]["content"] == "Thinking (2)"


def test_collapsible_thinking_thinking_not_counted_toward_tool_limit():
  """Thinking blocks don't count against the 5-tool limit."""
  steps = [ThinkingStep("answer", "Working")]
  steps.extend([ThinkingStep("thinking", f"thought {i}") for i in range(3)])
  steps.extend([ThinkingStep("tool", f"Bash: cmd{i}") for i in range(6)])
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  # 6 tools - limit 5 = 1 dropped
  assert "+1 earlier" in content
  # All 3 thinking blocks present
  assert "thought 0" in content
  assert "thought 2" in content


def test_collapsible_thinking_text_separates_groups_with_divider():
  """Each narrative text starts a new group with a --- divider."""
  steps = [
    ThinkingStep("answer", "Let me check"),
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("answer", "Now fixing"),
    ThinkingStep("tool", "Edit: a.py"),
  ]
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  assert "---" in content
  # Divider appears between groups, not at the start
  assert not content.startswith("---")
  # Exactly one divider (between the two text blocks)
  assert content.count("---") == 1


def test_collapsible_thinking_no_divider_for_single_group():
  """A single group (no second text) should have no divider."""
  steps = [
    ThinkingStep("answer", "Let me check"),
    ThinkingStep("tool", "Read: a.py"),
  ]
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  assert "---" not in content


def test_collapsible_thinking_escapes_angle_brackets():
  """Grep patterns with <<<< should not render as &lt;&lt;&lt;."""
  steps = [ThinkingStep("tool", "Grep: <<<<<<<")]
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  assert "<<" not in content  # raw pattern stripped
  assert "&lt;" not in content
  assert "‹‹‹‹‹‹‹" in content


def test_collapsible_thinking_text_truncated():
  long_text = "x" * 500
  steps = [ThinkingStep("answer", long_text)]
  panel = _collapsible_thinking(steps)
  content = _panel_content(panel)
  assert len(content) <= 310  # 300 + "..."
  assert content.endswith("...")


def test_collapsible_thinking_empty():
  """Empty steps list — should not normally be rendered but handle gracefully."""
  panel = _collapsible_thinking([])
  assert "Thinking (0)" in panel["header"]["title"]["content"]


# ---------------------------------------------------------------------------
# Timeline size bounding (SDK-#788 empty-card regression)
# ---------------------------------------------------------------------------

def _huge_single_group(n: int = 1500) -> list[ThinkingStep]:
  """A long turn's timeline: many thinking/tool steps, NO answer steps.

  A done card filters out answer steps, so the whole timeline collapses into
  a SINGLE uncapped group — exactly the shape that blew the card size limit
  and made Lark render an empty body (no exception → no fallback).
  """
  steps: list[ThinkingStep] = []
  for i in range(n):
    steps.append(ThinkingStep("thinking", f"reasoning block {i} " + "x" * 120))
    steps.append(ThinkingStep("tool", f"Read: /some/path/file_{i}.py"))
  return steps


def test_timeline_overflows_false_for_short_timeline():
  steps = [ThinkingStep("tool", "Read: a.py"), ThinkingStep("thinking", "hi")]
  assert timeline_overflows(steps) is False


def test_timeline_overflows_true_for_huge_single_group():
  assert timeline_overflows(_huge_single_group()) is True


def test_collapsible_thinking_trims_huge_timeline_under_budget():
  panel = _collapsible_thinking(_huge_single_group())
  # The panel itself must be bounded by the char budget (with margin).
  size = len(json.dumps(panel, ensure_ascii=False).encode("utf-8"))
  assert size <= TIMELINE_CHAR_BUDGET + 2000
  # A breadcrumb must explain the dropped entries.
  serialized = json.dumps(panel, ensure_ascii=False)
  assert "earlier timeline" in serialized


def test_done_card_with_huge_timeline_not_oversized():
  """The bug: a huge timeline made the done card exceed Lark's limit, which
  Lark accepted with code=0 but rendered empty. The trim must keep the card
  under the limit AND preserve the final answer body."""
  card = build_turn_card(
    "done", body="All 5 phases complete and committed.",
    steps=_huge_single_group(), elapsed=9000,
    usage={"input_tokens": 6},
  )
  assert is_card_oversized(card) is False
  assert "All 5 phases complete" in json.dumps(card, ensure_ascii=False)


def test_is_card_oversized_for_huge_body():
  big = build_turn_card("done", body="Z" * 40000, elapsed=1)
  assert is_card_oversized(big) is True
  assert card_content_bytes(big) > LARK_CARD_BYTE_LIMIT


def test_render_timeline_markdown_includes_all_steps():
  steps = [
    ThinkingStep("thinking", "first thought"),
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("answer", "interim answer"),
    ThinkingStep("tool", "Edit: b.py"),
  ]
  md = render_timeline_markdown(steps)
  assert "first thought" in md
  assert "Read: a.py" in md
  assert "interim answer" in md
  assert "Edit: b.py" in md


# ---------------------------------------------------------------------------
# build_turn_card — working phase
# ---------------------------------------------------------------------------

def test_working_card_basic():
  card = build_turn_card("working", current_tool="Read: file.py", elapsed=5)
  assert card["schema"] == "2.0"
  assert card["header"]["template"] == "grey"
  assert "Working..." in card["header"]["title"]["content"]
  elements = card["body"]["elements"]
  # Should have: markdown (current tool) + stop button
  assert any(e["tag"] == "markdown" for e in elements)
  assert any(e["tag"] == "column_set" for e in elements)  # stop button


def test_working_card_with_steps():
  steps = [
    ThinkingStep("answer", "Checking..."),
    ThinkingStep("tool", "Read: a.py"),
    ThinkingStep("tool", "Edit: b.py"),
  ]
  card = build_turn_card("working", current_tool="Edit: b.py", steps=steps)
  elements = card["body"]["elements"]
  # Should have: current_tool markdown, thinking collapsible, stop button
  assert elements[0]["tag"] == "markdown"
  assert "`Edit: b.py`" in elements[0]["content"]
  assert elements[1]["tag"] == "collapsible_panel"
  # 1 text = 1 group
  assert "Thinking (1)" in elements[1]["header"]["title"]["content"]


def test_working_card_status_notice_banner():
  card = build_turn_card(
    "working", status_notice="📖 Reading the recalled session transcript…")
  elements = card["body"]["elements"]
  banner = elements[0]
  assert banner["tag"] == "markdown"
  assert "Reading the recalled session transcript" in banner["content"]
  # Blue informational colour, distinct from rate-limit orange / compact grey.
  assert "color='blue'" in banner["content"]


def test_done_card_ignores_status_notice():
  # status_notice is a live working-phase hint; the done card must not
  # carry it (the banner is transient and cleared once progress streams).
  card = build_turn_card(
    "done", body="result", status_notice="should not appear", elapsed=3)
  import json
  assert "should not appear" not in json.dumps(card, ensure_ascii=False)


def test_working_card_escalating_title():
  card = build_turn_card("working", elapsed=100)
  assert "incredibly" in card["header"]["title"]["content"].lower()


def test_working_card_stop_button_has_chat_id():
  card = build_turn_card("working", chat_id="oc_123")
  elements = card["body"]["elements"]
  stop_btn = [e for e in elements if e.get("tag") == "column_set"][0]
  btn = stop_btn["columns"][0]["elements"][0]
  assert btn["value"]["action"] == "__stop__"
  assert btn["value"]["chat_id"] == "oc_123"


def test_working_card_with_body_only():
  """Body param still accepted for backwards compat but not used in working."""
  card = build_turn_card("working", body="ignored", elapsed=5)
  elements = card["body"]["elements"]
  # Only stop button when no steps and no current_tool
  assert elements[0]["tag"] == "column_set"


def test_continued_card_is_frozen_progress():
  steps = [
    ThinkingStep("answer", "Checking..."),
    ThinkingStep("tool", "Read: a.py"),
  ]
  card = build_turn_card(
    "continued",
    steps=steps,
    current_tool="Read: a.py",
    part_label="part 1",
    chat_id="oc_123",
  )
  assert card["header"]["template"] == "grey"
  assert card["header"]["title"]["content"] == "Earlier progress · part 1"
  elements = card["body"]["elements"]
  assert any(e["tag"] == "collapsible_panel" for e in elements)
  assert all(e.get("tag") != "column_set" for e in elements)


def test_working_card_renders_rate_limit_notice_above_tool():
  """Rate-limit banner sits above the current_tool block on the working card."""
  card = build_turn_card(
    "working",
    current_tool="Read: a.py",
    rate_limit_notice="⛔ Rate limit hit (five_hour) resets in 12m",
    elapsed=5,
    chat_id="oc_x",
  )
  elements = card["body"]["elements"]
  # First element is the orange rate-limit banner, second is the tool box.
  assert elements[0]["tag"] == "markdown"
  assert "Rate limit hit" in elements[0]["content"]
  assert "<font color='orange'>" in elements[0]["content"]
  assert elements[1]["tag"] == "markdown"
  assert "`Read: a.py`" in elements[1]["content"]


def test_working_card_no_rate_limit_notice_by_default():
  """Without an explicit notice the working card stays unchanged."""
  card = build_turn_card("working", current_tool="Read: a.py", chat_id="oc_x")
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "markdown"
  # No orange banner — the first element is the tool, not a notice.
  assert "Rate limit" not in elements[0]["content"]


def test_working_card_renders_compact_notice_after_thinking():
  """Compact-notice banner sits AFTER the collapsible thinking panel
  (outside it), so the compaction info text reads below thinking while
  still visible without expanding the panel.

  Regression: pre-refactor compaction surfaced as a ThinkingStep
  ("compact", "🗜 上下文压缩中…") that got grouped into the
  ``collapsible_thinking`` panel. The pause was invisible until the
  user expanded thinking — exactly the silence we were trying to fix.
  """
  steps = [ThinkingStep("tool", "Read: a.py")]
  card = build_turn_card(
    "working",
    steps=steps,
    compact_notice="🗜 上下文压缩中…",
    elapsed=12,
    chat_id="oc_x",
  )
  elements = card["body"]["elements"]
  indices = [
    i for i, el in enumerate(elements)
    if el.get("tag") == "markdown" and "压缩中" in el.get("content", "")
  ]
  assert len(indices) == 1
  banner_idx = indices[0]
  assert "<font color='grey'>" in elements[banner_idx]["content"]
  panel_idx = next(i for i, el in enumerate(elements)
                   if el.get("tag") == "collapsible_panel")
  assert banner_idx > panel_idx, "compact notice must sit after thinking"
  # The notice must NOT be duplicated inside the thinking timeline.
  for el in elements:
    if el.get("tag") == "collapsible_panel":
      assert "压缩" not in repr(el), (
        "compact notice leaked into collapsible thinking — banner only"
      )


def test_working_card_renders_both_notices_distinct_colors():
  """Rate-limit (orange) stays at the top while compact (grey) sits
  after the Thinking panel — distinct colours, distinct slots."""
  card = build_turn_card(
    "working",
    steps=[ThinkingStep("tool", "Read: a.py")],
    current_tool="Read: a.py",
    rate_limit_notice="⛔ Rate limit hit",
    compact_notice="🗜 上下文压缩中…",
    elapsed=5,
    chat_id="oc_x",
  )
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "markdown"
  assert "Rate limit" in elements[0]["content"]
  assert "<font color='orange'>" in elements[0]["content"]
  compact_idx = next(
    i for i, el in enumerate(elements)
    if "压缩中" in el.get("content", ""))
  panel_idx = next(i for i, el in enumerate(elements)
                   if el.get("tag") == "collapsible_panel")
  assert compact_idx > panel_idx
  assert "<font color='grey'>" in elements[compact_idx]["content"]


def test_working_card_no_compact_notice_by_default():
  """Without an explicit notice nothing changes."""
  card = build_turn_card("working", current_tool="Read: a.py", chat_id="oc_x")
  elements = card["body"]["elements"]
  for el in elements:
    if el.get("tag") == "markdown":
      assert "压缩" not in el["content"]


def test_stopping_card_preserves_working_content():
  steps = [ThinkingStep("tool", "Read: a.py"), ThinkingStep("answer", "Checking")]
  card = build_turn_card("stopping", current_tool="Read: a.py", steps=steps)
  assert card["header"]["title"]["content"] == "Stopping..."
  assert card["header"]["template"] == "orange"
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "markdown"
  assert "`Read: a.py`" in elements[0]["content"]
  assert elements[1]["tag"] == "collapsible_panel"
  assert not any(e["tag"] == "column_set" for e in elements)


def test_stopped_card_preserves_working_content():
  steps = [ThinkingStep("tool", "Edit: b.py")]
  card = build_turn_card("stopped", current_tool="Edit: b.py", steps=steps)
  assert card["header"]["title"]["content"] == "Stopped"
  assert card["header"]["template"] == "grey"
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "markdown"
  assert "`Edit: b.py`" in elements[0]["content"]
  assert not any(e["tag"] == "column_set" for e in elements)


# ---------------------------------------------------------------------------
# build_turn_card — done phase
# ---------------------------------------------------------------------------

def test_done_card_basic():
  card = build_turn_card("done", body="All done.", elapsed=15)
  # A finished turn's content IS the answer: no header band echoing it.
  assert "header" not in card
  assert is_done_card(card)
  elements = card["body"]["elements"]
  assert [e["content"] for e in elements] == [
    "<font color='grey'>Thought for 15s</font>", "All done."]


def test_only_a_failed_or_aborted_turn_keeps_a_header():
  """State bands survive where the state IS the message.

  A red "Error" / grey "Stopped" / orange "Stopping..." / grey "Earlier
  progress" band tells the user something the body does not; the green
  "Done ✓" band only repeated the answer, so it is gone, and the harness
  keys on ``is_done_card`` instead of a title.
  """
  assert "header" not in build_turn_card("done", body="x")
  assert not is_done_card(build_turn_card("error", body="boom"))
  assert not is_done_card(build_turn_card("stopped"))
  assert not is_done_card(build_turn_card("continued"))
  assert build_turn_card("error", body="boom")["header"]["template"] == "red"
  assert build_turn_card("stopped")["header"]["title"]["content"] == "Stopped"


def test_is_done_card_rejects_the_working_cards():
  """Permanent shape check: only the finished card passes ``is_done_card``.

  The ENTITY working card also carries no header, so "header-less" alone
  would call a live turn finished — the past-tense duration separates them. A card with a header is never done, whatever its body.
  """
  entity_working = build_entity_working_card()
  assert "header" not in entity_working
  assert not is_done_card(entity_working)
  assert not is_done_card(build_turn_card("working"))
  assert not is_done_card({"schema": "2.0"})
  assert not is_done_card(
    {"body": {"elements": [{"tag": "markdown", "text_size": "notation"}]},
     "header": {"title": {"tag": "plain_text", "content": "Done ✓"}}})


def test_is_done_card_reads_lark_round_tripped_json():
  """The marker must survive Lark stripping markdown properties.

  A live probe (2026-12-13) sent a real done card and read it back through
  the message-list API: Lark DROPS ``text_size`` and re-assigns
  ``element_id`` (``_2``/``_3``). A marker keyed on ``text_size`` passed every
  unit test against our own builder and matched NOTHING live — the harness
  would have timed out on every turn. This pins the rule to the returned
  shape, byte-for-byte what Lark answered.
  """
  as_lark_returns_it = {
    "body": {"direction": "vertical", "elements": [
      {"content": "probe answer", "element_id": "_2", "tag": "markdown"},
      {"content": "<font color='grey'>4s | session: deadbeef</font>",
       "element_id": "_3", "tag": "markdown"},
    ]},
    "config": {"enable_forward_interaction": False, "streaming_mode": False},
    "schema": "2.0",
  }
  assert is_done_card(as_lark_returns_it)
  assert _DONE_FOOTER_RE.match("<font color='grey'>1m 5s | 2k tokens</font>")
  assert _DONE_FOOTER_RE.match('<font color="grey">0s</font>')
  # A model's own grey line never leads with an elapsed value.
  assert not _DONE_FOOTER_RE.match("<font color='grey'>好的，我看看。</font>")


def test_done_card_with_usage():
  card = build_turn_card(
    "done", body="Result.", elapsed=90,
    usage={
      "input_tokens": 5000,
      "cache_read_input_tokens": 1200,
      "cache_creation_input_tokens": 0,
      "output_tokens": 300,
      "total_tokens": 6500,
    },
  )
  elements = card["body"]["elements"]
  assert elements[0]["content"] == "<font color='grey'>Thought for 1m 30s</font>"
  text = elements[-1]["content"]
  assert "1m 30s" not in text
  # Per-turn breakdown: i / cr / o (cw omitted because it's 0 here; total
  # omitted entirely — see _usage_text docstring).
  assert "total" not in text
  assert "i 5,000" in text
  assert "cr 1,200" in text
  assert "o 300" in text
  assert "cw" not in text


def test_done_card_with_steps():
  steps = [ThinkingStep("tool", "Read: x.py"), ThinkingStep("answer", "Found it")]
  card = build_turn_card("done", body="Done.", steps=steps, elapsed=5)
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "collapsible_panel"
  assert elements[0]["header"]["title"]["content"] == "Worked for 5s"
  assert elements[1]["content"] == "Done."
  assert len(elements) == 2


def test_control_ignoring_a_tool_on_an_earlier_part_changes_the_title():
  steps = [ThinkingStep("thinking", "Reviewing the result")]

  def title(has_tool_calls):
    card = build_turn_card("done", steps=steps, elapsed=5,
                           has_tool_calls=has_tool_calls)
    return card["body"]["elements"][0]["header"]["title"]["content"]

  assert title(True) == "Worked for 5s"
  assert title(None) == "Thought for 5s"


def test_done_card_preserves_compact_notice():
  card = build_turn_card(
    "done",
    body="Done.",
    steps=[ThinkingStep("tool", "Read: a.py")],
    compact_notice="🗜 Context compacted: 12k → 4k tokens",
  )
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "collapsible_panel"
  assert elements[1]["content"] == "Done."
  assert "Context compacted" in elements[2]["content"]
  assert len(elements) == 3


# ---------------------------------------------------------------------------
# build_turn_card — error phase
# ---------------------------------------------------------------------------

def test_error_card_basic():
  card = build_turn_card("error", body="**Timeout**", elapsed=30)
  assert card["header"]["template"] == "red"
  assert card["header"]["title"]["content"] == "Error"
  elements = card["body"]["elements"]
  assert elements[0]["content"] == "<font color='grey'>Thought for 30s</font>"
  assert elements[1]["content"] == "**Timeout**"


def test_error_card_with_steps():
  steps = [ThinkingStep("tool", "$ long-running-cmd")]
  card = build_turn_card("error", body="**Timed out**", steps=steps, elapsed=60)
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "collapsible_panel"


# ---------------------------------------------------------------------------
# build_turn_card — invalid phase
# ---------------------------------------------------------------------------

def test_invalid_phase_raises():
  try:
    build_turn_card("invalid")
    assert False, "Should raise ValueError"
  except ValueError:
    pass


def test_response_phase_removed():
  """Response phase no longer exists — should raise."""
  try:
    build_turn_card("response")
    assert False, "Should raise ValueError"
  except ValueError:
    pass


# ---------------------------------------------------------------------------
# build_card (V2 simple card)
# ---------------------------------------------------------------------------

def test_build_card_basic():
  card = build_card("Hello", body="World", color="blue")
  assert card["schema"] == "2.0"
  assert card["header"]["template"] == "blue"
  assert card["header"]["title"]["content"] == "Hello"
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "markdown"
  assert elements[0]["content"] == "World"


def test_build_card_with_buttons():
  card = build_card(
    "Approve?",
    body="Run this tool?",
    buttons=[("Yes", "approve", "primary"), ("No", "deny", "danger")],
    chat_id="oc_1",
  )
  elements = card["body"]["elements"]
  btn_row = [e for e in elements if e.get("tag") == "column_set"][0]
  assert len(btn_row["columns"]) == 2
  assert btn_row["columns"][0]["elements"][0]["value"]["action"] == "approve"
  assert btn_row["columns"][1]["elements"][0]["value"]["action"] == "deny"


def test_build_card_with_note():
  card = build_card("Status", note="Session: abc123")
  elements = card["body"]["elements"]
  footer = [e for e in elements if e.get("text_size") == "notation"][0]
  assert "abc123" in footer["content"]


def test_build_card_empty_body():
  card = build_card("Title")
  elements = card["body"]["elements"]
  assert not any(e.get("tag") == "markdown" for e in elements)


# ---------------------------------------------------------------------------
# build_markdown_card
# ---------------------------------------------------------------------------

def test_markdown_card_basic():
  card = build_markdown_card("# Hello\nWorld")
  assert card["schema"] == "2.0"
  assert "header" not in card
  assert card["body"]["elements"][0]["content"] == "# Hello\nWorld"


def test_markdown_card_with_title():
  card = build_markdown_card("Content", title="Info", color="purple")
  assert card["header"]["title"]["content"] == "Info"
  assert card["header"]["template"] == "purple"


# ---------------------------------------------------------------------------
# build_form_select
# ---------------------------------------------------------------------------

def test_form_select_basic():
  options = [
    {"text": "Option A", "value": "a"},
    {"text": "Option B", "value": "b"},
  ]
  card = build_form_select("Pick one", options)
  assert card["schema"] == "2.0"
  assert card["header"]["title"]["content"] == "Pick one"
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "select_static"
  assert len(elements[0]["options"]) == 2
  assert elements[0]["options"][0]["value"] == "a"
  assert elements[0]["options"][1]["text"]["content"] == "Option B"


def test_form_select_with_chat_id():
  card = build_form_select("Title", [{"text": "X", "value": "x"}], chat_id="oc_99")
  select = card["body"]["elements"][0]
  assert select["value"]["chat_id"] == "oc_99"


def test_form_select_empty_options():
  card = build_form_select("Empty", [])
  assert card["body"]["elements"][0]["options"] == []


# ---------------------------------------------------------------------------
# build_model_picker_card
# ---------------------------------------------------------------------------

def _find_element(elements, tag):
  for el in elements:
    if isinstance(el, dict) and el.get("tag") == tag:
      return el
  raise AssertionError(f"No element with tag {tag!r} in {elements!r}")


def test_model_picker_card_structure():
  """Picker wraps the dropdown in a Lark V2 form so selection only
  fires when Submit is clicked. Each option's value carries the
  ``model_switch:<name>`` discriminator the daemon routes on."""
  options = [
    ("claude-opus-4-7", "claude-opus-4-7"),
    ("claude-sonnet-4-6", "claude-sonnet-4-6"),
  ]
  card = build_model_picker_card(
    options,
    current_model="claude-opus-4-7",
    current_agent="claude",
    chat_id="oc_abc",
  )
  assert card["schema"] == "2.0"
  assert card["header"]["title"]["content"] == "Switch Model"

  elements = card["body"]["elements"]
  summary = _find_element(elements, "markdown")
  assert "claude-opus-4-7" in summary["content"]
  assert "claude" in summary["content"]

  form = _find_element(elements, "form")
  assert form["name"] == "model_picker_form"
  form_elements = form["elements"]

  select = _find_element(form_elements, "select_static")
  assert select["name"] == "model"
  values = [opt["value"] for opt in select["options"]]
  assert values == [
    "model_switch:claude-opus-4-7",
    "model_switch:claude-sonnet-4-6",
  ]
  labels = [opt["text"]["content"] for opt in select["options"]]
  assert labels == ["claude-opus-4-7", "claude-sonnet-4-6"]

  # Submit button — exact official Card JSON 2.0 form-submit shape:
  #   * ``form_action_type: "submit"`` (the documented field; NOT action_type)
  #   * a DIRECT child of the form (a button nested in a column_set isn't
  #     treated as the form's submit trigger → clicking fires nothing → 200530)
  #   * a ``name`` (required; the callback puts it in action.name, while
  #     form_value carries only the data components — so the named submit does
  #     NOT pollute the single-field form_value the relay routes on).
  button = _find_element(form_elements, "button")
  assert button is not None, form_elements
  assert not any(e.get("tag") == "column_set" for e in form_elements), form_elements
  assert button["form_action_type"] == "submit"
  assert "action_type" not in button, button
  assert button["name"] == "submit"
  assert button["type"] == "primary"
  assert button["value"] == {"action": "model_picker_submit", "chat_id": "oc_abc"}


def test_model_picker_card_info_and_hint():
  card = build_model_picker_card(
    [("opus", "claude-opus-4-7")],
    current_model="claude-opus-4-7",
    current_agent="claude",
    chat_id="",
    info="Models from the CLI.\n\nConfig default: `opus`.",
    hint="Pick a model and click Submit. Or type `/model FILTER` to narrow it.",
  )
  elements = card["body"]["elements"]
  blob = json.dumps(elements, ensure_ascii=False)
  # Picker details render as a plain markdown element
  # (NOT wrapped in <font>) so a \n\n paragraph break can't split the
  # span and leak a bare </font>.
  info_el = next(
    e for e in elements
    if e.get("tag") == "markdown" and "Config default" in e.get("content", ""))
  assert "<font" not in info_el["content"]
  # Hint present and single-line (no \n\n), so its <font> wrapper is safe.
  assert "Pick a model" in blob
  hint_el = elements[-1]
  assert "Pick a model" in hint_el["content"]
  assert "\n\n" not in hint_el["content"]


def test_model_picker_card_note_never_leaks_unbalanced_font():
  """Regression: the picker footer must never produce an unbalanced
  <font> span. The original bug stuffed a multi-line catalog +
  `/model <name>` into a single <font>-wrapped note; the `\\n\\n`
  paragraph break split the span and Lark leaked a bare </font>, and
  the literal `<name>` opened a stray tag. Guard both: every <font>
  occurrence is matched by a </font> in the same markdown element, and
  no element carries a raw `<name>`-style tag."""
  card = build_model_picker_card(
    [("claude-opus-4-7", "claude-opus-4-7")],
    current_model="claude-opus-4-7",
    current_agent="claude",
    chat_id="oc_x",
    info="Models from the CLI.\n\nConfig default: `opus`.",
    hint="Pick a model and click Submit. Or type `/model FILTER` to narrow it.",
  )
  for el in card["body"]["elements"]:
    content = el.get("content", "") if isinstance(el, dict) else ""
    assert content.count("<font") == content.count("</font>"), el
    assert "<name>" not in content, el


def test_model_picker_card_empty_options():
  card = build_model_picker_card(
    [],
    current_model="claude-opus-4-7",
    current_agent="claude",
    chat_id="",
  )
  form = _find_element(card["body"]["elements"], "form")
  select = _find_element(form["elements"], "select_static")
  assert select["options"] == []


# ---------------------------------------------------------------------------
# build_model_switched_card (locked post-submit state)
# ---------------------------------------------------------------------------

def test_model_switched_card_ok_has_no_form():
  """After a successful submit the picker is rebuilt WITHOUT a form —
  no dropdown, no Submit button — so it can't be re-submitted with a
  stale model list. It prominently shows the current agent + model."""
  card = build_model_switched_card(
    agent="claude", model="claude-sonnet-4-6", ok=True)
  blob = json.dumps(card, ensure_ascii=False)
  assert card["header"]["template"] == "green"
  assert "Switched" in card["header"]["title"]["content"]
  # No interactive elements survive the lock.
  assert "select_static" not in blob
  assert "form" not in blob
  assert "form_action_type" not in blob
  assert "model_switch:" not in blob
  # Current agent + model prominently shown.
  assert "claude" in blob
  assert "claude-sonnet-4-6" in blob


def test_model_switched_card_error_state():
  """A stale-picker submit (model incompatible with the now-current
  agent) locks to an orange error card naming the attempted model and
  keeping the unchanged current agent/model — still no form."""
  card = build_model_switched_card(
    agent="codex", model="gpt-5.5", ok=False,
    attempted="claude-sonnet-4-6",
    reason="`claude-sonnet-4-6` isn't available for agent **codex**.")
  blob = json.dumps(card, ensure_ascii=False)
  assert card["header"]["template"] == "orange"
  assert "select_static" not in blob and "form_action_type" not in blob
  assert "claude-sonnet-4-6" in blob  # attempted
  assert "gpt-5.5" in blob            # unchanged current
  assert "codex" in blob


# ---------------------------------------------------------------------------
# build_agent_picker_card / build_agent_switched_card
# ---------------------------------------------------------------------------

def test_agent_picker_card_structure():
  """Mirrors test_model_picker_card_structure: options carry the
  ``agent_switch:<name>`` discriminator, submit button uses
  ``form_action_type: "submit"`` with action ``agent_picker_submit``."""
  options = [
    ("claude (default: claude-opus-4-7)", "claude"),
    ("codex (default: gpt-5.5)", "codex"),
    ("opencode (default: default)", "opencode"),
  ]
  card = build_agent_picker_card(
    options,
    current_agent="claude",
    current_model="claude-opus-4-7",
    chat_id="oc_abc",
  )
  assert card["schema"] == "2.0"
  assert card["header"]["title"]["content"] == "Switch Agent"

  elements = card["body"]["elements"]
  summary = _find_element(elements, "markdown")
  assert "claude" in summary["content"]
  assert "claude-opus-4-7" in summary["content"]

  form = _find_element(elements, "form")
  assert form["name"] == "agent_picker_form"
  form_elements = form["elements"]

  select = _find_element(form_elements, "select_static")
  assert select["name"] == "agent"
  values = [opt["value"] for opt in select["options"]]
  assert values == [
    "agent_switch:claude",
    "agent_switch:codex",
    "agent_switch:opencode",
  ]

  button = _find_element(form_elements, "button")
  # Same V2 form-submit shape as the model picker — see that test's docstring.
  assert button["form_action_type"] == "submit"
  assert "action_type" not in button
  assert button["name"] == "submit"
  assert button["value"] == {"action": "agent_picker_submit", "chat_id": "oc_abc"}


def test_agent_switched_card_ok_has_no_form():
  card = build_agent_switched_card(agent="codex", model="gpt-5.5", ok=True)
  blob = json.dumps(card, ensure_ascii=False)
  assert card["header"]["template"] == "green"
  assert "Switched" in card["header"]["title"]["content"]
  assert "codex" in blob
  # Locked: no interactive elements.
  assert "select_static" not in blob
  assert "form_action_type" not in blob


def test_agent_switched_card_error_state():
  card = build_agent_switched_card(
    agent="claude", model="claude-opus-4-7", ok=False,
    attempted="bogus", reason="Unknown agent `bogus`.",
  )
  blob = json.dumps(card, ensure_ascii=False)
  assert card["header"]["template"] == "orange"
  assert "Not Switched" in card["header"]["title"]["content"]
  assert "bogus" in blob
  # Still locked — no form survives the error state either.
  assert "select_static" not in blob and "form_action_type" not in blob


# ---------------------------------------------------------------------------
# build_form_input
# ---------------------------------------------------------------------------

def test_form_input_basic():
  card = build_form_input("Enter name")
  assert card["schema"] == "2.0"
  assert card["header"]["title"]["content"] == "Enter name"
  elements = card["body"]["elements"]
  assert elements[0]["tag"] == "input"
  assert elements[0]["name"] == "user_input"


def test_form_input_placeholder():
  card = build_form_input("Question", placeholder="Type your answer")
  inp = card["body"]["elements"][0]
  assert inp["placeholder"]["content"] == "Type your answer"


def test_form_input_default_placeholder():
  card = build_form_input("Question")
  inp = card["body"]["elements"][0]
  assert inp["placeholder"]["content"] == "Type here..."


def test_form_input_with_chat_id():
  card = build_form_input("Q", chat_id="oc_42")
  inp = card["body"]["elements"][0]
  assert inp["value"]["chat_id"] == "oc_42"


# ---------------------------------------------------------------------------
# build_ask_user_question_card
# ---------------------------------------------------------------------------

def _question(text, header, options, multi_select=False):
  return {
    "question": text,
    "header": header,
    "options": [{"label": label} for label in options],
    "multiSelect": multi_select,
  }


def test_askq_card_single_question_basic():
  card = build_ask_user_question_card(
    questions=[_question("Where?", "Screen", ["Login", "Match"])],
    chat_id="oc_42",
    nonce="abc123",
  )
  assert card["schema"] == "2.0"
  assert card["header"]["title"]["content"] == "Question from Claude"
  # header markdown + question markdown + button row(s) + Other row + footer note
  elements = card["body"]["elements"]
  # Last element is the footer note
  assert any("notation" in str(e) or "10-min" in str(e) for e in elements)
  # Verify at least one column_set with our action prefix
  found = False
  for el in elements:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          action = child.get("value", {}).get("action", "")
          if action.startswith("askq:abc123:0:"):
            found = True
  assert found, "expected at least one askq:abc123:0:* button"


def test_askq_card_button_action_strings():
  """Each option button gets action `askq:{nonce}:{qidx}:{oidx}`."""
  card = build_ask_user_question_card(
    questions=[_question("Where?", "Screen", ["Login", "Match", "Profile"])],
    chat_id="oc_x",
    nonce="N1",
  )
  actions: list[str] = []
  for el in card["body"]["elements"]:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          a = child.get("value", {}).get("action", "")
          if a:
            actions.append(a)
  # 3 option buttons + 1 "Other" button
  assert "askq:N1:0:0" in actions
  assert "askq:N1:0:1" in actions
  assert "askq:N1:0:2" in actions
  assert "askq:N1:0:other" in actions


def test_askq_card_multi_question():
  """Multiple questions are stacked with hr separators."""
  card = build_ask_user_question_card(
    questions=[
      _question("Where?", "Screen", ["A", "B"]),
      _question("Severity?", "How bad?", ["P0", "P3"]),
    ],
    chat_id="oc_x",
    nonce="abc",
  )
  elements = card["body"]["elements"]
  hr_count = sum(1 for e in elements if e.get("tag") == "hr")
  assert hr_count == 1, "expected one hr divider between two questions"
  # Verify both q0 and q1 buttons are present
  actions: list[str] = []
  for el in elements:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          a = child.get("value", {}).get("action", "")
          if a:
            actions.append(a)
  assert any(a.startswith("askq:abc:0:") for a in actions)
  assert any(a.startswith("askq:abc:1:") for a in actions)


def test_askq_card_multi_select_has_done_button():
  card = build_ask_user_question_card(
    questions=[_question("Pick any", "Tags", ["a", "b", "c"], multi_select=True)],
    chat_id="oc_x",
    nonce="N",
  )
  actions: list[str] = []
  for el in card["body"]["elements"]:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          a = child.get("value", {}).get("action", "")
          if a:
            actions.append(a)
  assert "askq:N:0:done" in actions


def test_askq_card_renders_selected_with_check():
  """Already-selected options show with a leading check mark and primary color."""
  card = build_ask_user_question_card(
    questions=[_question("Where?", "Screen", ["Login", "Match"])],
    chat_id="oc_x",
    nonce="N",
    answers={0: "Login"},
  )
  found_check = False
  for el in card["body"]["elements"]:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          label = child.get("text", {}).get("content", "")
          if label.startswith("✓ A · Login"):
            assert child.get("type") == "primary"
            found_check = True
  assert found_check, "expected selected option to render with ✓ and primary type"


def test_askq_card_lists_options_and_descriptions_in_body():
  """Options render as BODY text with their explanations, not only as
  buttons: the model's lead-in prose lands in the collapsed Thinking
  panel, so a button-only card left the user asking what each option meant
  (2026-11-15)."""
  question = {
    "question": "「暗的不够暗」指的是哪一层？",
    "header": "具体哪一层",
    "multiSelect": False,
    "options": [
      {"label": "柱身蓝太亮，想要更深",
       "description": "柱子本身太亮，压低柱身亮度，让蓝色更沉"},
      {"label": "没亮的灯还有微光",
       "description": "本该全灭的那几颗仍然留着一层光"},
    ],
  }
  card = build_ask_user_question_card(
    questions=[question], chat_id="oc_x", nonce="N")

  body_md = "\n".join(
    el.get("content", "") for el in card["body"]["elements"]
    if el.get("tag") == "markdown")

  assert "**A.** 柱身蓝太亮，想要更深" in body_md
  assert "柱子本身太亮，压低柱身亮度，让蓝色更沉" in body_md
  assert "**B.** 没亮的灯还有微光" in body_md
  assert "本该全灭的那几颗仍然留着一层光" in body_md
  # The question itself stays visible above the option list.
  assert "「暗的不够暗」指的是哪一层？" in body_md


def _askq_buttons(card):
  """(caption, action, type) for every button in an askq card."""
  out = []
  elements = card["body"]["elements"]
  for el in elements:
    if el.get("tag") != "column_set":
      continue
    for col in el.get("columns", []):
      for child in col.get("elements", []):
        out.append((
          child.get("text", {}).get("content", ""),
          child.get("value", {}).get("action", ""),
          child.get("type", ""),
        ))
  return out


def test_askq_card_buttons_carry_a_short_marker_not_the_full_label():
  """A long option label must not be the button caption — Lark clips a
  one-line button, which cut the label off mid-clause. The button shows
  ``A · <clipped>`` and the body holds the full text."""
  long_label = "说话跟音量，停顿再呼吸，安静超过半秒才切回呼吸"
  card = build_ask_user_question_card(
    questions=[{"question": "灯怎么改？", "header": "灯语义",
                "options": [{"label": long_label, "description": "两种感觉都要"}],
                "multiSelect": False}],
    chat_id="oc_x", nonce="N")

  caption = next(c for c, a, _ in _askq_buttons(card) if a == "askq:N:0:0")
  assert caption.startswith("A · ")
  assert caption.endswith("…")
  from nemo.cards import _display_width
  assert _display_width(caption) <= 4 + 12, caption
  assert long_label not in caption
  # Full label still reachable in the body.
  body_md = "\n".join(
    el.get("content", "") for el in card["body"]["elements"]
    if el.get("tag") == "markdown")
  assert long_label in body_md


def test_askq_card_short_labels_are_not_needlessly_clipped():
  card = build_ask_user_question_card(
    questions=[_question("Where?", "Screen", ["Login", "Match"])],
    chat_id="oc_x", nonce="N")
  captions = [c for c, _, _ in _askq_buttons(card)]
  assert "A · Login" in captions
  assert "B · Match" in captions


def test_askq_card_markers_restart_per_question():
  card = build_ask_user_question_card(
    questions=[
      _question("Where?", "Screen", ["Login", "Match"]),
      _question("Severity?", "How bad?", ["P0", "P3"]),
    ],
    chat_id="oc_x", nonce="N")
  captions = {a: c for c, a, _ in _askq_buttons(card)}
  assert captions["askq:N:0:0"].startswith("A · ")
  assert captions["askq:N:1:0"].startswith("A · ")
  assert captions["askq:N:1:1"].startswith("B · ")


def test_askq_card_has_a_tap_or_type_hint():
  card = build_ask_user_question_card(
    questions=[_question("Where?", "Screen", ["Login"])],
    chat_id="oc_x", nonce="N")
  body = str(card)
  assert "type your answer in chat" in body


def test_askq_card_chat_id_in_buttons():
  """Every button carries chat_id so card actions route correctly."""
  card = build_ask_user_question_card(
    questions=[_question("Q?", "Q", ["a"])],
    chat_id="oc_42",
    nonce="N",
  )
  for el in card["body"]["elements"]:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          assert child.get("value", {}).get("chat_id") == "oc_42"


def test_askq_card_no_questions_still_renders():
  """Empty questions list produces a card with just the footer (defensive)."""
  card = build_ask_user_question_card(
    questions=[],
    chat_id="oc_x",
    nonce="N",
  )
  assert card["schema"] == "2.0"
  assert isinstance(card["body"]["elements"], list)


# ---------------------------------------------------------------------------
# build_turn_card with embedded AskUserQuestion state
# ---------------------------------------------------------------------------


def test_turn_card_working_renders_pending_question_inline():
  """A PendingQuestion on the working card injects question header,
  options buttons (with chat_id) and an 'Other' fallback button."""
  from nemo.channel import PendingQuestion

  pending = PendingQuestion(
    questions=[_question("Where?", "Screen", ["Login", "Match"])],
    nonce="N1",
  )
  card = build_turn_card(
    "working",
    steps=[],
    elapsed=5,
    chat_id="oc_x",
    pending_question=pending,
  )
  elements = card["body"]["elements"]
  # Header markdown for the question must appear inline (not via a
  # separate card body wrapper).
  assert any(
    e.get("tag") == "markdown" and "Screen" in e.get("content", "")
    for e in elements
  )
  # Option + Other action strings show up with the right nonce/qidx/oidx.
  actions: list[str] = []
  for el in elements:
    if el.get("tag") == "column_set":
      for col in el.get("columns", []):
        for child in col.get("elements", []):
          a = child.get("value", {}).get("action", "")
          if a:
            actions.append(a)
  assert "askq:N1:0:0" in actions
  assert "askq:N1:0:1" in actions
  assert "askq:N1:0:other" in actions


def test_turn_card_working_renders_answered_summary_above_thinking():
  """Answered questions render as a compact `❓ … → ✅ …` line near the
  top of the card, before the current_tool / thinking sections."""
  from nemo.channel import AnsweredQuestion

  answered = [
    AnsweredQuestion(header="Severity", question="How bad?", answer="P0"),
    AnsweredQuestion(header="Where", question="Which screen?", answer="Login"),
  ]
  card = build_turn_card(
    "working",
    steps=[ThinkingStep("thinking", "looking around")],
    elapsed=12,
    chat_id="oc_x",
    answered_questions=answered,
    current_tool="Bash: grep",
  )
  elements = card["body"]["elements"]
  # First element is the answered-questions block.
  assert elements[0].get("tag") == "markdown"
  content = elements[0]["content"]
  assert "❓ **Severity**" in content
  assert "✅ P0" in content
  assert "❓ **Where**" in content
  assert "✅ Login" in content
  # Answered block appears before current_tool and thinking panel.
  positions = {
    "answered": 0,
    "current_tool": next(
      i for i, e in enumerate(elements)
      if e.get("tag") == "markdown" and "`Bash: grep`" in e.get("content", "")
    ),
    "thinking": next(
      i for i, e in enumerate(elements)
      if e.get("tag") == "collapsible_panel"
    ),
  }
  assert positions["answered"] < positions["current_tool"] < positions["thinking"]


def test_turn_card_done_carries_answered_questions():
  """The done card keeps the answered-question summary so the terminal
  card shows what the user picked, not just the model's final reply."""
  from nemo.channel import AnsweredQuestion

  answered = [AnsweredQuestion(
    header="Severity", question="How bad?", answer="P0")]
  card = build_turn_card(
    "done",
    body="ok",
    steps=[],
    elapsed=20,
    answered_questions=answered,
  )
  found = False
  for el in card["body"]["elements"]:
    if el.get("tag") == "markdown" and "❓ **Severity**" in el.get("content", ""):
      assert "✅ P0" in el["content"]
      found = True
      break
  assert found, "expected answered summary in the done card body"


def test_turn_card_stopped_drops_pending_question():
  """Once the turn is stopping/stopped/done the in-flight question
  buttons must go away — there's no live handler waiting for clicks."""
  from nemo.channel import PendingQuestion

  pending = PendingQuestion(
    questions=[_question("Q?", "Q", ["a"])],
    nonce="N",
  )
  for phase in ("stopping", "stopped", "done", "error"):
    card = build_turn_card(
      phase,
      body="x",
      steps=[],
      elapsed=1,
      pending_question=pending,
    )
    for el in card["body"]["elements"]:
      if el.get("tag") == "column_set":
        for col in el.get("columns", []):
          for child in col.get("elements", []):
            a = child.get("value", {}).get("action", "")
            assert not a.startswith("askq:"), \
              f"{phase} card must not show askq buttons (saw {a})"


def test_turn_card_pending_other_answer_renders_confirmation_line():
  """When a question has a typed 'Other' answer that isn't in the
  option list, the card must render a visible '✓ Your answer: <text>'
  confirmation line — otherwise clicking Other + typing a reply has
  no visual feedback on the card and looks like the bot ignored it."""
  from nemo.channel import PendingQuestion

  pending = PendingQuestion(
    questions=[_question("颜色", "颜色", ["red", "blue", "green"])],
    nonce="N",
    answers={0: "绿色"},  # free-text, not in options
  )
  card = build_turn_card("working", steps=[], elapsed=1,
                         chat_id="oc_x", pending_question=pending)
  found = False
  for el in card["body"]["elements"]:
    if el.get("tag") == "markdown":
      content = el.get("content", "")
      if "Your answer" in content and "绿色" in content:
        found = True
        break
  assert found, "expected '✓ Your answer: 绿色' confirmation line in card"


def test_turn_card_pending_option_answer_does_not_add_confirmation_line():
  """When the answer matches a predefined option (click, not Other),
  the option button already shows ✓ + primary color — no extra
  confirmation line is needed."""
  from nemo.channel import PendingQuestion

  pending = PendingQuestion(
    questions=[_question("Where?", "Screen", ["Login", "Match"])],
    nonce="N",
    answers={0: "Login"},  # matches an option label
  )
  card = build_turn_card("working", steps=[], elapsed=1,
                         chat_id="oc_x", pending_question=pending)
  for el in card["body"]["elements"]:
    if el.get("tag") == "markdown":
      assert "Your answer" not in el.get("content", "")


def test_turn_card_multi_select_answer_renders_as_list():
  """Multi-select answers render comma-separated in the summary line."""
  from nemo.channel import AnsweredQuestion

  answered = [AnsweredQuestion(
    header="Tags", question="Pick any", answer=["a", "c"])]
  card = build_turn_card("done", body="", steps=[], elapsed=1,
                         answered_questions=answered)
  for el in card["body"]["elements"]:
    if el.get("tag") == "markdown" and "Tags" in el.get("content", ""):
      assert "a, c" in el["content"]
      return
  raise AssertionError("expected multi-select answer rendered as 'a, c'")


# ---------------------------------------------------------------------------
# build_session_picker_card / build_session_recalled_card
# ---------------------------------------------------------------------------

def test_session_picker_card_structure():
  """Feishu has no radio group, so the recall picker renders one block per
  session — a multi-line markdown description + a dedicated Recall button
  (plain card.action, not a form submit). Each button's value carries the
  ``session_recall:<uuid>`` discriminator the daemon routes on, and the
  full per-session text stays visible (not collapsed into a dropdown)."""
  options = [
    ("**`01fe69c7` · claude · opus-4-7 · 2h ago**\nfix the bug", "01fe69c7-aaaa"),
    ("**`bbbbbbbb` · codex · gpt-5 · 1d ago**\nadd feature", "bbbbbbbb-cccc"),
  ]
  card = build_session_picker_card(options, chat_id="oc_abc")
  assert card["schema"] == "2.0"
  assert card["header"]["title"]["content"] == "Recall Session"

  elements = card["body"]["elements"]
  # No form / dropdown — the whole point of the radio-style redesign.
  blob = json.dumps(elements, ensure_ascii=False)
  assert "form" not in blob and "select_static" not in blob

  # Each session's full description is present as markdown (multi-line).
  md_blob = "\n".join(
    e.get("content", "") for e in elements if e.get("tag") == "markdown")
  assert "fix the bug" in md_blob and "add feature" in md_blob
  assert "opus-4-7" in md_blob  # model visible, not just a one-liner

  # One Recall button per session, each carrying its uuid discriminator.
  buttons = [
    btn
    for el in elements if el.get("tag") == "column_set"
    for col in el["columns"]
    for btn in col["elements"] if btn.get("tag") == "button"
  ]
  assert [b["value"]["action"] for b in buttons] == [
    "session_recall:01fe69c7-aaaa",
    "session_recall:bbbbbbbb-cccc",
  ]
  assert all(b["text"]["content"] == "Recall" for b in buttons)
  assert all(b["value"]["chat_id"] == "oc_abc" for b in buttons)


def test_session_recalled_card_has_no_form():
  """The locked post-submit card drops the dropdown + button so the same
  pick can't be re-submitted."""
  card = build_session_recalled_card(
    uuid="01fe69c7-aaaa", agent="claude", model="claude-opus-4-7")
  blob = json.dumps(card, ensure_ascii=False)
  assert "select_static" not in blob
  assert "form_action_type" not in blob
  assert "01fe69c7" in blob
  assert "claude-opus-4-7" in blob


def test_monitor_cadence_reads_the_poll_interval_from_the_command():
  """The Monitor tool has no interval field — it is a `sleep` in the command.

  The LAST sleep is the loop's poll wait; an earlier one is a one-off delay
  before the loop even starts. The timeout is the tool's own cap.
  """
  assert monitor_cadence(
    "until [ -f /tmp/x.exit ]; do sleep 20; done; echo done", 3600000
  ) == "每 20 秒检查一次 · 最长 1 小时"
  assert monitor_cadence(
    "sleep 5; while true; do grep ERR log; sleep 2m; done", 0
  ) == "每 2 分钟检查一次"
  assert monitor_cadence("sleep 0.5; echo hi", 0) == "每 500 毫秒检查一次"
  # Nothing to report: no sleep, no timeout.
  assert monitor_cadence("tail -f train.log", 0) == ""
  # Timeout alone is still useful.
  assert monitor_cadence("", 900000) == "最长 15 分钟"


# ---------------------------------------------------------------------------
# Rich blocks — ```chart fences and inline colour
# ---------------------------------------------------------------------------

_CHART_MD = (
  "Spend by day:\n"
  "```chart\n"
  '{"type":"bar","data":{"values":[{"d":"Mon","n":3}]},'
  '"xField":"d","yField":"n"}\n'
  "```\n"
  "Peak was Monday."
)


def _chart_elements(card):
  return [
    el for el in card["body"]["elements"]
    if el.get("tag") == "chart"
  ]


def test_chart_fence_becomes_a_native_chart_element():
  card = build_turn_card("done", body=_CHART_MD, elapsed=1)
  charts = _chart_elements(card)
  assert len(charts) == 1
  assert charts[0]["chart_spec"]["type"] == "bar"
  assert charts[0]["chart_spec"]["xField"] == "d"
  # The prose either side survives as markdown, and the fence itself is gone.
  body = json.dumps(card, ensure_ascii=False)
  assert "Spend by day:" in body
  assert "Peak was Monday." in body
  assert "```chart" not in body


_CHART_WITH_COLOR = _CHART_MD.replace('"type":"bar",',
                                      '"type":"bar","color":"#E65A50",')
_LOCAL_IMAGE = "![鼻梁截图](/tmp/eye-v/nose-review.png)"


def test_a_chart_color_string_becomes_a_palette():
  card = build_turn_card("done", body=_CHART_WITH_COLOR)
  assert _chart_elements(card)[0]["chart_spec"]["color"] == ["#E65A50"]


def test_control_without_color_normalization_the_card_sends_a_string():
  with mock.patch("nemo.cards._normalize_chart_color", side_effect=lambda spec: spec):
    card = build_turn_card("done", body=_CHART_WITH_COLOR)
  assert _chart_elements(card)[0]["chart_spec"]["color"] == "#E65A50"


def test_local_image_is_a_caption_in_live_and_done_cards():
  body = f"鼻梁检查\n\n{_LOCAL_IMAGE}\n\n保留这段正文。"
  expected = "鼻梁检查\n\n鼻梁截图（图片未嵌入）\n\n保留这段正文。"
  assert entity_answer_content(body) == expected
  done = build_turn_card("done", body=body, steps=[ThinkingStep("thinking", body)])
  assert done["body"]["elements"][1]["content"] == expected
  assert _LOCAL_IMAGE not in json.dumps(done, ensure_ascii=False)


def test_markdown_image_normalization_preserves_keys_and_code_examples():
  body = f"![上传图](img_v3_valid)\n\n`{_LOCAL_IMAGE}`\n\n```md\n{_LOCAL_IMAGE}\n```"
  assert rich_elements(body) == [{"tag": "markdown", "content": body}]


def test_control_without_image_normalization_feishu_receives_the_local_path():
  with mock.patch("nemo.cards._normalize_markdown_images", return_value=_LOCAL_IMAGE):
    assert _LOCAL_IMAGE in entity_answer_content(_LOCAL_IMAGE)
    assert rich_elements(_LOCAL_IMAGE)[0]["content"] == _LOCAL_IMAGE


_ACSM_PATH = "/Users/example/Downloads/ACSM - Resistance Training Position Stand 2026.pdf"
_NSCA_CITATION = (
  ':codex-file-citation{path="/Users/example/Downloads/'
  'NSCA - Foundations of Fitness Programming.pdf" purpose="output"}'
)
_NSCA_SITE = "[NSCA 官方页面](https://www.nsca.com/education/tools-and-resources)"


@pytest.mark.parametrize(("reference", "expected"), [
  (f"[打开 ACSM PDF]({_ACSM_PATH})", f"`{_ACSM_PATH}`"),
  (f"[打开 ACSM PDF](<{_ACSM_PATH}>)", f"`{_ACSM_PATH}`"),
  (_NSCA_CITATION, "`NSCA - Foundations of Fitness Programming.pdf`"),
])
def test_local_file_references_render_in_preview_answer_and_timeline(reference, expected):
  body = f"已保存 {reference}\n\n{_NSCA_SITE}"
  rendered = f"已保存 {expected}\n\n{_NSCA_SITE}"
  timeline_text = f"已保存 {expected} {_NSCA_SITE}"
  step = ThinkingStep("answer", body)
  assert entity_answer_content(body) == rendered
  assert entity_step_element(0, step)["content"] == timeline_text

  done = build_turn_card("done", body=body, steps=[step])
  timeline, answer = done["body"]["elements"][:2]
  assert timeline["elements"][0]["content"] == timeline_text
  assert answer["content"] == rendered


def test_control_without_file_reference_normalization_both_forms_reach_lark():
  body = f"[打开 ACSM PDF]({_ACSM_PATH})\n\n{_NSCA_CITATION}"
  with mock.patch("nemo.cards._normalize_file_references", side_effect=lambda text, **_: text):
    assert entity_answer_content(body) == body
    assert rich_elements(body)[0]["content"] == body
    assert _NSCA_CITATION in entity_step_element(0, ThinkingStep("answer", body))["content"]


def test_file_reference_normalization_preserves_code_and_remote_links():
  local_link = r"[local](C:\work\notes.pdf)"
  body = (f"``{local_link} and {_NSCA_CITATION}``\n\n"
          f"```md\n{local_link}\n{_NSCA_CITATION}\n```\n\n"
          rf"\{local_link} \{_NSCA_CITATION}" "\n\n"
          "[Lark](lark://client/chat/open) [Web](//example.com/file.pdf)")
  assert entity_answer_content(body) == body
  assert rich_elements(body)[0]["content"] == body


def test_file_references_in_fold_keep_paths_and_source_lines():
  body = ("```fold Files\n"
          "[download](file:///tmp/report.pdf) [workspace](./src/app.py:42)\n"
          ':codex-file-citation[codex-file-citation]{path="src/{archive}/app.py" '
          'purpose="source" line_range_start=42}\n```')
  fold = rich_elements(body)[0]
  assert fold["elements"][0]["content"] == (
    "`file:///tmp/report.pdf` `./src/app.py:42`\n`src/{archive}/app.py:42`")


def test_live_preview_holds_an_unfinished_file_citation():
  start = '已保存 :codex-file-citation{path="/tmp/Report.pdf"'
  assert entity_answer_content("已保存 :codex-file-cit") == "已保存 "
  assert entity_answer_content(start) == "已保存 "
  assert entity_answer_content(start + ' purpose="output"}') == "已保存 `Report.pdf`"
  assert rich_elements(start)[0]["content"] == start


def test_horizontal_bar_fields_are_corrected_when_reversed():
  """Horizontal bars need xField=value / yField=category.

  The reversed order renders both axes with no bars at all — the exact
  "chart didn't render, only axes" report from 2026-12-09.
  """
  md = (
    "```chart\n"
    '{"type":"bar","direction":"horizontal",'
    '"data":{"values":[{"档位":"80%+","人数":4},{"档位":"5% 以下","人数":1}]},'
    '"xField":"档位","yField":"人数"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["xField"] == "人数"
  assert spec["yField"] == "档位"


def test_vertical_bar_fields_are_corrected_when_reversed():
  md = (
    "```chart\n"
    '{"type":"bar","data":{"values":[{"day":"Mon","n":3}]},'
    '"xField":"n","yField":"day"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["xField"] == "day"
  assert spec["yField"] == "n"


def test_correctly_ordered_bar_is_left_alone():
  md = (
    "```chart\n"
    '{"type":"bar","direction":"horizontal",'
    '"data":{"values":[{"day":"Mon","n":3}]},'
    '"xField":"n","yField":"day"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["xField"] == "n"
  assert spec["yField"] == "day"


def test_scatter_with_two_numeric_fields_is_left_alone():
  md = (
    "```chart\n"
    '{"type":"scatter","data":{"values":[{"a":1,"b":2}]},'
    '"xField":"a","yField":"b"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["xField"] == "a"
  assert spec["yField"] == "b"


def test_control_swapped_bar_fields_without_normalization_stay_broken():
  """Permanent control: the reorder comes from _normalize_bar_axes()."""
  md = (
    "```chart\n"
    '{"type":"bar","direction":"horizontal",'
    '"data":{"values":[{"k":"A","v":3}]},"xField":"k","yField":"v"}\n'
    "```"
  )
  with mock.patch(
    "nemo.cards._normalize_bar_axes", side_effect=lambda spec: spec,
  ):
    spec = rich_elements(md)[0]["chart_spec"]
  assert spec["xField"] == "k"
  assert spec["yField"] == "v"



def test_pie_uses_category_and_value_fields_even_when_a_model_writes_x_and_y():
  """VChart pie reads categoryField/valueField; xField/yField draws nothing.

  Lark accepts the wrong spec with code=0 and renders an empty plot, so the
  only symptom is "饼图没有渲染出来" with no log line (2026-12-09).
  """
  md = (
    "```chart\n"
    '{"type":"pie","innerRadius":0.6,'
    '"data":{"values":[{"k":"渲染","v":40},{"k":"解析","v":30}]},'
    '"xField":"k","yField":"v"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["categoryField"] == "k"
  assert spec["valueField"] == "v"


def test_word_cloud_maps_x_and_y_to_name_and_value_fields():
  md = (
    "```chart\n"
    '{"type":"wordCloud","data":{"values":[{"n":"nemo","w":3}]},'
    '"xField":"n","yField":"w"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["nameField"] == "n"
  assert spec["valueField"] == "w"


def test_canonical_pie_fields_are_not_overwritten():
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"name","valueField":"count",'
    '"xField":"k","yField":"v"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["categoryField"] == "name"
  assert spec["valueField"] == "count"


def test_control_pie_without_field_normalization_stays_empty():
  """Permanent control: the mapping comes from _normalize_chart_fields()."""
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"xField":"k","yField":"v"}\n'
    "```"
  )
  with mock.patch(
    "nemo.cards._normalize_chart_fields", side_effect=lambda spec: spec,
  ):
    spec = rich_elements(md)[0]["chart_spec"]
  assert "categoryField" not in spec
  assert "valueField" not in spec


def test_prompt_teaches_the_pie_field_pair():
  """The prompt must name categoryField/valueField for pie: a model that
  only knows xField/yField writes a chart that silently renders empty."""
  from nemo.cards import CARD_RENDERING_HINT
  assert "categoryField" in CARD_RENDERING_HINT
  assert "valueField" in CARD_RENDERING_HINT


def test_string_chart_title_is_rewritten_to_the_object_form():
  """A VChart title is an object; a bare string fails the chart component
  and Lark renders the WHOLE card body empty (2026-12-10, oc_623b670a…).
  """
  md = (
    "```chart\n"
    '{"type":"bar","data":{"values":[{"name":"a","mau":1}]},'
    '"xField":"mau","yField":"name","direction":"horizontal",'
    '"title":"月活（亿）"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["title"] == {"text": "月活（亿）"}


def test_control_string_chart_title_without_normalization_ships_a_bare_string():
  """Permanent control: the rewrite comes from _normalize_chart_title().

  Without it the spec keeps the bare string — the exact shape a live A/B
  on Lark proved renders the card body empty (get_message elements:null)
  while the object form renders.
  """
  md = (
    "```chart\n"
    '{"type":"bar","data":{"values":[{"name":"a","mau":1}]},'
    '"xField":"mau","yField":"name","title":"月活（亿）"}\n'
    "```"
  )
  with mock.patch(
    "nemo.cards._normalize_chart_title", side_effect=lambda spec: spec,
  ):
    spec = rich_elements(md)[0]["chart_spec"]
  assert spec["title"] == "月活（亿）"


def test_object_and_list_chart_titles_pass_through_untouched():
  md_obj = (
    "```chart\n"
    '{"type":"bar","data":{"values":[{"n":1,"v":2}]},'
    '"xField":"n","yField":"v","title":{"text":"t"}}\n'
    "```"
  )
  md_list = (
    "```chart\n"
    '{"type":"bar","data":{"values":[{"n":1,"v":2}]},'
    '"xField":"n","yField":"v","title":[{"text":"t1"},{"text":"t2"}]}\n'
    "```"
  )
  assert rich_elements(md_obj)[0]["chart_spec"]["title"] == {"text": "t"}
  assert rich_elements(md_list)[0]["chart_spec"]["title"] == [
    {"text": "t1"}, {"text": "t2"}]


def test_blank_chart_title_is_dropped():
  md = (
    "```chart\n"
    '{"type":"bar","data":{"values":[{"n":1,"v":2}]},'
    '"xField":"n","yField":"v","title":"   "}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert "title" not in spec


def test_prompt_teaches_the_chart_title_shape():
  """The hint must show the object form: a model that writes a bare string
  title gets an empty card, not an error."""
  from nemo.cards import CARD_RENDERING_HINT
  assert '"title":{"text":"' in CARD_RENDERING_HINT


def test_prompt_explains_pie_inner_radius():
  """The hint must state the pairing rule: a donut needs BOTH radii, and a
  lone innerRadius renders as nothing. The old wording ("0-1 fraction …
  0.6 wide ring") produced exactly the broken spec — the model obeyed it
  and shipped innerRadius:0.6 alone (2026-12-10, oc_623b670a…)."""
  from nemo.cards import CARD_RENDERING_HINT
  assert "BOTH radii" in CARD_RENDERING_HINT
  assert '"outerRadius":0.9' in CARD_RENDERING_HINT
  assert "lone innerRadius" in CARD_RENDERING_HINT
  assert "SOLID pie" in CARD_RENDERING_HINT


def test_pie_inner_radius_alone_gets_an_outer_radius():
  """A lone innerRadius is degenerate in VChart: its default outer radius
  behaves like ~0.6, so innerRadius >= 0.6 makes the hole the same size as
  the pie — a zero-thickness ring that renders as NOTHING on every VChart
  version Lark bundles (1.6.9/1.8.3/1.10.1/1.12.3, measured). The renderer
  pairs it with Lark's documented doughnut outer radius."""
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"k","valueField":"v","innerRadius":0.6}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["innerRadius"] == 0.6
  assert spec["outerRadius"] == 0.9


def test_control_lone_inner_radius_without_normalization_stays_degenerate():
  """Permanent control: without _normalize_pie_radii the spec ships a lone
  innerRadius — the exact shape that renders as nothing."""
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"k","valueField":"v","innerRadius":0.6}\n'
    "```"
  )
  with mock.patch(
    "nemo.cards._normalize_pie_radii", side_effect=lambda spec: spec,
  ):
    spec = rich_elements(md)[0]["chart_spec"]
  assert "outerRadius" not in spec


def test_percentage_string_inner_radius_becomes_a_decimal():
  """VChart multiplies the layout radius by the raw value; a string is NaN
  geometry and fails silently. "60%" and "60" both mean 0.6."""
  for written, expected in (('"60%"', 0.6), ('"60"', 0.6), ('"0.6"', 0.6)):
    md = (
      "```chart\n"
      '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
      '"categoryField":"k","valueField":"v","innerRadius":'
      + written + "}\n"
      "```"
    )
    spec = rich_elements(md)[0]["chart_spec"]
    assert spec["innerRadius"] == expected, written
    assert spec["outerRadius"] == 0.9


def test_inner_radius_ge_outer_radius_is_clamped():
  """inner >= outer is the same zero-thickness-ring failure as a lone
  innerRadius; the renderer clamps the hole below the pie."""
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"k","valueField":"v",'
    '"innerRadius":0.95,"outerRadius":0.9}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["innerRadius"] < spec["outerRadius"]


def test_pie_with_both_valid_radii_passes_through():
  """Lark's documented doughnut shape must survive untouched."""
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"k","valueField":"v",'
    '"innerRadius":0.3,"outerRadius":0.9}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert spec["innerRadius"] == 0.3
  assert spec["outerRadius"] == 0.9


def test_solid_pie_gets_no_injected_outer_radius():
  """No innerRadius → nothing to pair; injecting an outer would silently
  shrink a pie the model never asked to change."""
  md = (
    "```chart\n"
    '{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"k","valueField":"v"}\n'
    "```"
  )
  spec = rich_elements(md)[0]["chart_spec"]
  assert "outerRadius" not in spec
  assert "innerRadius" not in spec


def test_wrapped_chart_spec_honours_aspect_ratio():
  md = (
    "```chart\n"
    '{"chart_spec":{"type":"pie","data":{"values":[{"k":"a","v":1}]},'
    '"categoryField":"k","valueField":"v"},"aspect_ratio":"1:1"}\n'
    "```"
  )
  el = rich_elements(md)[0]
  assert el["tag"] == "chart"
  assert el["aspect_ratio"] == "1:1"
  assert el["chart_spec"]["type"] == "pie"


def test_invalid_chart_spec_falls_back_to_a_code_block(caplog):
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("before\n```chart\n{not json}\n```\nafter")
  assert [el["tag"] for el in els] == ["markdown", "markdown", "markdown"]
  assert "```json" in els[1]["content"]
  assert "chart block not rendered" in caplog.text


def test_unsupported_chart_type_is_not_rendered():
  els = rich_elements(
    '```chart\n{"type":"sankey","data":{"values":[]}}\n```')
  assert els[0]["tag"] == "markdown"
  assert "```json" in els[0]["content"]


def test_unclosed_chart_fence_stays_markdown():
  text = "```chart\n{\"type\":\"line\"}\n"
  els = rich_elements(text)
  assert len(els) == 1
  assert els[0]["tag"] == "markdown"
  assert "```chart" in els[0]["content"]


def test_ordinary_code_fence_is_untouched():
  text = "```json\n{\"type\":\"line\"}\n```"
  els = rich_elements(text)
  assert [el["tag"] for el in els] == ["markdown"]
  assert els[0]["content"] == text


def test_chart_count_is_capped_per_card():
  block = (
    "```chart\n"
    '{"type":"line","data":{"values":[{"x":1,"y":2}]},"xField":"x","yField":"y"}\n'
    "```"
  )
  els = rich_elements("\n".join([block] * (MAX_CHARTS_PER_CARD + 1)))
  charts = [el for el in els if el.get("tag") == "chart"]
  assert len(charts) == MAX_CHARTS_PER_CARD
  # The surplus block is still shown, as a code block.
  assert any("```json" in el.get("content", "") for el in els)


def test_font_tag_is_closed_at_a_paragraph_break():
  """Lark leaks a literal </font> when a font tag spans a blank line."""
  text = "<font color='red'>line one\n\nline two"
  out = rich_elements(text)[0]["content"]
  assert out == "<font color='red'>line one</font>\n\nline two"


def test_font_tag_inside_a_code_fence_is_untouched():
  text = "```html\n<font color='red'>x\n\ny</font>\n```"
  out = rich_elements(text)[0]["content"]
  assert out == text


def test_control_without_rich_elements_the_fence_stays_plain_markdown(monkeypatch):
  """Permanent control: the chart element comes from rich_elements(), not
  from build_turn_card() emitting it some other way. Patching rich_elements
  back to a plain markdown passthrough must lose the chart component."""
  monkeypatch.setattr(
    "nemo.cards.rich_elements",
    lambda text: [{"tag": "markdown", "content": text}])
  card = build_turn_card("done", body=_CHART_MD, elapsed=1)
  assert _chart_elements(card) == []
  assert "```chart" in json.dumps(card, ensure_ascii=False)


def test_panel_fence_becomes_an_interactive_container():
  els = rich_elements(
    "```panel orange\n**Spend spike** on Monday\n```")
  assert len(els) == 1
  el = els[0]
  assert el["tag"] == "interactive_container"
  assert el["background_style"] == "nemo_bg_orange"
  assert el["elements"][0]["tag"] == "markdown"
  assert "Spend spike" in el["elements"][0]["content"]


def test_panel_without_a_colour_uses_the_default_background():
  el = rich_elements("```panel\nplain\n```")[0]
  assert el["background_style"] == "default"


# --- tag-formed containers are accepted as fences --------------------------
#
# The prompt teaches the fence, but it also teaches INLINE HTML (<font>,
# <text_tag>), so a model routinely generalises to <panel blue>…</panel>.
# That arrived as literal text (2026-12-09, oc_9d7ad8e2…), so the parser
# rewrites the tag form instead of trusting the model to pick the right one.

def test_html_panel_tags_become_an_interactive_container():
  els = rich_elements(
    "模型的横截面是超椭圆。\n\n"
    "<panel blue>\n模型对角线（过中心、沿 45° 方向的最长弦）＝ 132.45 mm\n"
    "</panel>\n\n对比时注意区分两个“对角线”。")
  panels = [el for el in els if el["tag"] == "interactive_container"]
  assert len(panels) == 1
  assert panels[0]["background_style"] == "nemo_bg_blue"
  content = panels[0]["elements"][0]["content"]
  assert "132.45 mm" in content
  # The surrounding prose is still markdown, in order.
  assert els[0]["tag"] == "markdown"
  assert "超椭圆" in els[0]["content"]
  assert els[-1]["tag"] == "markdown"


def test_html_fold_tags_become_a_collapsible_panel():
  el = rich_elements(
    "<fold 详细数据>\nline one\n\nline two\n</fold>")[0]
  assert el["tag"] == "collapsible_panel"
  assert el["header"]["title"] == {"tag": "plain_text", "content": "详细数据"}
  assert "line two" in el["elements"][0]["content"]


def test_html_panel_tag_with_attributes_picks_the_colour():
  """<panel type="green"> names its tint in an attribute; the word carries
  the intent even though it is not the bare colour token."""
  el = rich_elements('<panel type="green">\nok\n</panel>')[0]
  assert el["background_style"] == "nemo_bg_green"


def test_html_container_on_one_line_is_accepted():
  el = rich_elements("<panel green>all clear</panel>")[0]
  assert el["tag"] == "interactive_container"
  assert el["background_style"] == "nemo_bg_green"
  assert "all clear" in el["elements"][0]["content"]


def test_a_panel_tag_glued_to_its_prose_is_still_rendered():
  """2026-12-11, oc_9d7ad8e2…: the model wrote
  ``<panel green>…</panel>：后面还有话`` — a pair sharing its line with the
  prose that follows. The line-anchored patterns only accepted a tag alone
  on its line, so the user saw the raw ``<panel green>`` on the card."""
  els = rich_elements(
    "第一段。\n"
    "<panel green>刚才那一轮就是解除了 G4a</panel>：后面还有说明。\n\n"
    "结束。")
  panels = [el for el in els if el["tag"] == "interactive_container"]
  assert len(panels) == 1
  assert panels[0]["background_style"] == "nemo_bg_green"
  assert "解除" in panels[0]["elements"][0]["content"]
  blob = json.dumps(els, ensure_ascii=False)
  assert "<panel" not in blob and "</panel>" not in blob
  # the prose that followed the closing tag survives the rewrite
  assert any("后面还有说明" in (el.get("content") or "") for el in els)


def test_a_multi_line_panel_may_carry_prose_on_its_tag_lines():
  """Same alias, other shape: text after the opening tag or after the
  closing tag, with the body spanning lines."""
  els = rich_elements("<panel blue>第一行\n第二行\n</panel>：后续")
  assert els[0]["tag"] == "interactive_container"
  assert els[0]["background_style"] == "nemo_bg_blue"
  body = els[0]["elements"][0]["content"]
  assert "第一行" in body and "第二行" in body
  assert els[1]["tag"] == "markdown"
  assert "后续" in els[1]["content"]


def test_a_malformed_inline_container_stays_literal():
  """A nested or empty pair cannot be rewritten faithfully; the author's
  text comes back verbatim rather than as a broken fence."""
  for raw in ("<panel><panel>y</panel></panel>", "<panel></panel>"):
    els = rich_elements(raw)
    assert [el["tag"] for el in els] == ["markdown"]
    assert raw in els[0]["content"]


def test_control_without_inline_expansion_the_glued_panel_stays_literal(
    monkeypatch):
  """Permanent control: the inline expansion is what renders the pair. With
  it patched out the exact reported shape leaks as literal text, so this
  test can never pass on the broken behaviour."""
  monkeypatch.setattr("nemo.cards._inline_tag_segments", lambda raw: None)
  els = rich_elements("<panel green>解除 G4a</panel>：后面")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "<panel green>" in els[0]["content"]


def test_html_tags_inside_a_code_fence_are_left_alone():
  """The author is showing the tag syntax, not writing a container."""
  els = rich_elements("```html\n<panel blue>\nx\n</panel>\n```")
  assert len(els) == 1
  assert els[0]["tag"] == "markdown"
  assert "<panel blue>" in els[0]["content"]


def test_an_unclosed_html_panel_stays_markdown():
  els = rich_elements("<panel blue>\nno closing tag")
  assert [el["tag"] for el in els] == ["markdown"]


def test_control_without_tag_normalisation_the_panel_stays_literal(monkeypatch):
  """Permanent control: the tag form renders as a Panel only because
  _normalize_html_containers rewrites it. Without that step the user sees
  the tags as text — the exact bug reported on 2026-12-09."""
  monkeypatch.setattr(
    "nemo.cards._normalize_html_containers", lambda text: text)
  els = rich_elements("<panel blue>\ncallout\n</panel>")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "<panel blue>" in els[0]["content"]


def test_every_block_syntax_the_prompt_teaches_actually_parses():
  """CARD_RENDERING_HINT is the only syntax the model is told about, so
  every fenced example in it must produce the rich element it promises.
  This is the guard that stops prompt and parser drifting apart again —
  the 2026-12-09 bug was a model writing a form the parser did not know,
  while nothing in CI compared the two. Teaching a fourth block kind
  without teaching the parser fails here, because every opener in the
  hint must be a real fence kind and must render."""
  import re
  from nemo.cards import CARD_RENDERING_HINT, _RICH_FENCE_KINDS
  openers = re.findall(r"^```(\w+)", CARD_RENDERING_HINT, re.MULTILINE)
  assert openers == ["chart", "panel", "fold"]
  assert set(openers) <= _RICH_FENCE_KINDS
  els = rich_elements(CARD_RENDERING_HINT)
  rich = [el["tag"] for el in els if el["tag"] != "markdown"]
  assert len(rich) == len(openers), (
    "a block syntax taught in CARD_RENDERING_HINT did not render")
  assert rich == ["chart", "interactive_container", "collapsible_panel"]


def test_a_malformed_container_tag_is_logged_not_silently_dropped(caplog):
  """An unclosed tag must not leak onto the card, and must leave a trace:
  before this, wrong model syntax degraded to plain text with no log line."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("<panel blue>\nno closing tag")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "<panel blue>" not in els[0]["content"]
  assert "container tag rendered as plain text" in caplog.text
  assert "<panel blue>" in caplog.text


def test_a_container_tag_inside_a_code_fence_is_not_logged(caplog):
  """Documenting the syntax is not a malformed block."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    rich_elements("```html\n<panel blue>\nx\n</panel>\n```")
  assert "container tag left as literal text" not in caplog.text


def test_nested_tag_blocks_nest_instead_of_ending_early():
  """A stack, not a regex: the inner close ends the INNER block."""
  el = rich_elements(
    "<panel blue>\nouter\n<panel green>\ninner\n</panel>\n</panel>")[0]
  assert el["tag"] == "interactive_container"
  assert el["background_style"] == "nemo_bg_blue"
  inner = next(c for c in el["elements"] if c["tag"] == "interactive_container")
  assert inner["background_style"] == "nemo_bg_green"
  assert "inner" in inner["elements"][0]["content"]


def test_a_mismatched_close_does_not_swallow_the_body(caplog):
  """`<fold>` closed by `</panel>` is malformed: the author's text comes
  back literally instead of a container silently eating the prose."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("<fold t>\nbody\n</panel>")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "body" in els[0]["content"]
  assert "container tag left as literal text" in caplog.text


def test_an_empty_tag_block_stays_literal():
  """Lark gets no element list, so an empty container is not a card block."""
  els = rich_elements("<panel blue>\n</panel>")
  assert [el["tag"] for el in els] == ["markdown"]


def test_an_unclosed_tag_block_logs_once_not_once_per_line(caplog):
  """A 100-line unclosed panel must not flood the log."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("<panel blue>\n" + "正文\n" * 100)
  assert [el["tag"] for el in els] == ["markdown"]
  assert caplog.text.count("container tag rendered as plain text") == 1


def test_a_fold_opener_missing_its_closing_bracket_still_renders():
  """2026-12-10 (oc_623b670a…): the model wrote the tag form but dropped
  the ``>`` on the opener — ``<fold 完整模型清单`` — so the block leaked
  onto the card as bare text and the log carried only the orphan
  ``</fold>``. A tag line missing just its ``>`` is still a tag attempt:
  a close of the same kind is what confirms the intent."""
  els = rich_elements(
    '<fold 完整模型清单（你问的“还有哪些模型”）\n'
    '- 千问：auto、qwen4-max\n'
    '</fold>')
  assert [el["tag"] for el in els] == ["collapsible_panel"]
  assert els[0]["header"]["title"]["content"].startswith("完整模型清单")


def test_control_a_strict_opener_lets_the_bare_fold_leak(monkeypatch, caplog):
  """Permanent control: with the pre-fix strict opener regex (closing
  ``>`` required) the same message renders as literal markdown — the bug
  reported on 2026-12-10. This is what proves the regression test above
  passes because of the lenient opener, not for some other reason."""
  import re
  monkeypatch.setattr(
    "nemo.cards._OPEN_CONTAINER_TAG_RE",
    re.compile(r"^[ \t]*<(panel|fold)(?:[ \t]+([^<>]*))?[ \t]*>[ \t]*$",
               re.IGNORECASE))
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements('<fold 完整模型清单\n- 千问：auto\n</fold>')
  assert [el["tag"] for el in els] == ["markdown"]
  assert "<fold 完整模型清单" in els[0]["content"]
  assert "container tag left as literal text" in caplog.text


def test_a_bracketless_opener_with_no_close_keeps_its_text_but_not_the_tag(
    caplog):
  """Tolerance must not invent containers, and must not leak the tag either:
  ``<fold 标题`` with no close renders its title and body as plain markdown
  (2026-12-11, oc_9db72…: a raw ``<fold …>`` on the card)."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("<fold 标题\nbody")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "<fold" not in els[0]["content"]
  assert "标题" in els[0]["content"]
  assert "body" in els[0]["content"]
  assert caplog.text.count("container tag rendered as plain text") == 1


def test_control_without_salvage_an_unclosed_tag_leaks_verbatim(monkeypatch):
  """Permanent control: the old 'keep the opener line verbatim' behaviour is
  what put a raw `<fold …>` on the card."""
  monkeypatch.setattr(
    "nemo.cards._salvage_unclosed",
    lambda kind, info, opener, body: [opener, *body])
  els = rich_elements("<fold 标题\nbody")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "<fold 标题" in els[0]["content"]


def test_nested_unclosed_tags_drop_both_tags_and_keep_every_line():
  els = rich_elements("<panel blue>\nouter\n<fold t>\ninner")
  content = els[0]["content"]
  assert "<panel" not in content and "<fold" not in content
  for text in ("outer", "inner", "t"):
    assert text in content


# --- foreign HTML detection (log only, with one narrow rewrite) -----------
#
# Lark renders a fixed set of inline tags; anything else shows verbatim.
# Measured leak rate was 0 over 477 sessions / 60 days, so this only names
# the tag in the log. The single exception is the unambiguous mangled
# `<span text_tag='c'>…</span>` form, which is repaired.

def test_a_mangled_text_tag_is_repaired():
  """A model that substitutes span for text_tag must not leak both tags."""
  els = rich_elements("状态 <span text_tag='green'>已完成</span>")
  assert els[0]["content"] == "状态 <font color='green'>已完成</font>"


def test_a_repaired_span_is_not_reported_as_foreign(caplog):
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    rich_elements("<span text_tag='green'>已完成</span>")
  assert "renders verbatim" not in caplog.text


def test_a_mangled_span_inside_inline_code_is_left_verbatim():
  """Documenting the mangled form must not have the example rewritten.

  The live (non-code) example still goes through the text_tag -> font
  downgrade, because that is what actually reaches the client.
  """
  text = "别写 `<span text_tag='green'>x</span>`，要写 `<text_tag color='green'>x</text_tag>`"
  els = rich_elements(text)
  assert els[0]["content"] == (
    "别写 `<span text_tag='green'>x</span>`，要写 "
    "`<text_tag color='green'>x</text_tag>`")


def test_a_font_tag_wrapped_in_backticks_is_warned_about(caplog):
  """The user-visible leak: a reply put its <font> inside an inline code span,
  so Lark printed the tag literally instead of styling the text. The span
  stays verbatim (documentation examples must), but the log names the slip."""
  text = "全量测试 `<font color='green'>1984 passed</font>`，2 skipped"
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements(text)
  assert els[0]["content"] == text
  assert "wraps an inline <font>/<text_tag> in backticks" in caplog.text


def test_the_prompt_forbids_wrapping_a_font_tag_in_backticks():
  from nemo.cards import CARD_RENDERING_HINT
  assert "Never wrap a <font> tag" in CARD_RENDERING_HINT
  assert "in backticks" in CARD_RENDERING_HINT


# --- text_tag -> font downgrade -------------------------------------------
#
# <text_tag> is newer than <font>; a client that does not know it prints the
# whole tag literally. The incident: 2026-12-13 (oc_623b…), a Done card
# showed `<text_tag color='red'>流传的 IPO 信息均不属实</text_tag>` verbatim
# while the grey <font> byline on the same card rendered. text_tag is
# therefore rewritten to <font> at build time.

def test_a_text_tag_on_a_done_card_is_downgraded_to_font():
  """The real incident: a Done card body carries the tag into the builder."""
  card = build_turn_card(
    "done", body="<text_tag color='red'>流传的 IPO 信息均不属实</text_tag>")
  contents = [
    el["content"] for el in card["body"]["elements"]
    if el.get("tag") == "markdown"]
  assert contents[1] == "<font color='red'>流传的 IPO 信息均不属实</font>"
  assert not any("text_tag" in c for c in contents)


def test_text_tag_colors_map_to_font_colors():
  els = rich_elements(
    "<text_tag color='blue'>b</text_tag> "
    "<text_tag color='orange'>o</text_tag> "
    "<text_tag color='lime'>l</text_tag>")
  assert els[0]["content"] == (
    "<font color='blue'>b</font> <font color='orange'>o</font> "
    "<font color='grey'>l</font>")


def test_a_text_tag_without_a_color_keeps_the_text_only():
  els = rich_elements("<text_tag>裸标签</text_tag>")
  assert els[0]["content"] == "<font color='grey'>裸标签</font>"


def test_an_unpaired_text_tag_drops_its_markup_but_keeps_the_text():
  assert rich_elements("<text_tag color='red'>没闭合")[0]["content"] == "没闭合"
  assert rich_elements("没闭合</text_tag")[0]["content"] == "没闭合"


def test_text_tag_inside_code_is_left_verbatim():
  fenced = "```html\n<text_tag color='red'>x</text_tag>\n```"
  assert rich_elements(fenced)[0]["content"] == fenced
  inline = "写 `<text_tag color='red'>x</text_tag>` 这样"
  assert rich_elements(inline)[0]["content"] == inline


def test_a_text_tag_in_a_fold_title_is_stripped():
  """A collapsible_panel title is plain_text, so no markup may survive."""
  els = rich_elements(
    "```fold <text_tag color='grey'>详情</text_tag>\n正文\n```")
  fold = els[0]
  assert fold["tag"] == "collapsible_panel"
  assert fold["header"]["title"]["content"] == "详情"


def test_control_without_the_downgrade_a_text_tag_leaks():
  """Falsifies the test above: with the rewrite patched out, the tag ships."""
  from nemo import cards
  with mock.patch.object(cards, "_normalize_inline_html", lambda t: t):
    els = cards.rich_elements(
      "<text_tag color='red'>流传的 IPO 信息均不属实</text_tag>")
  assert els[0]["content"] == (
    "<text_tag color='red'>流传的 IPO 信息均不属实</text_tag>")


def test_control_a_plain_span_is_still_left_alone(caplog):
  """The repair is limited to the `text_tag=` attribute; bare HTML stays
  verbatim, so a legitimate <span>/<b> is never silently rewritten."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("<span class='x'>y</span>")
  assert els[0]["content"] == "<span class='x'>y</span>"
  assert "renders verbatim: span" in caplog.text


def test_a_foreign_html_tag_in_the_reply_is_logged(caplog):
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    els = rich_elements("这是 <b>重点</b>，见 <a href='x'>链接</a>")
  assert [el["tag"] for el in els] == ["markdown"]
  assert "reply contains HTML Lark renders verbatim: b, a" in caplog.text


def test_lark_inline_tags_are_not_reported(caplog):
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    rich_elements(
      "<font color='red'>x</font> "
      "<text_tag color='blue'>y</text_tag> <at id=ou_1></at>")
  assert "renders verbatim" not in caplog.text


def test_html_inside_code_is_not_reported(caplog):
  """A fence or inline span is the author showing syntax, not formatting."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    rich_elements("```html\n<b>x</b>\n```\n\n行内 `<i>y</i>` 示例")
  assert "renders verbatim" not in caplog.text


def test_a_tag_form_container_is_not_reported_as_foreign(caplog):
  """panel/fold have their own handling — no duplicate warning."""
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    rich_elements("<panel blue>\n<u>under</u>\n</panel>")
  assert "container tag left as literal text" not in caplog.text
  assert "renders verbatim: u" in caplog.text




def test_panel_with_an_unknown_colour_falls_back(caplog):
  with caplog.at_level(logging.WARNING, logger="nemo.cards"):
    el = rich_elements("```panel neongreen\nx\n```")[0]
  assert el["background_style"] == "default"
  assert "unknown colour" in caplog.text


# --- panel tint contrast: light in light mode, dark in dark mode -----------

def _rgba_rgb(value: str) -> tuple[int, int, int]:
  import re
  m = re.fullmatch(r"rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*[\d.]+)?\)", value)
  assert m, f"not an rgba colour: {value}"
  return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _wcag_luminance(value: str) -> float:
  """Relative luminance per WCAG (0 = black, 1 = white)."""
  def lin(c: int) -> float:
    c = c / 255
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
  r, g, b = _rgba_rgb(value)
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _contrast(a: str, b: str) -> float:
  la, lb = sorted((_wcag_luminance(a), _wcag_luminance(b)), reverse=True)
  return (la + 0.05) / (lb + 0.05)


def _colour_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
  return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


BLACK = "rgba(0,0,0,1)"
WHITE = "rgba(255,255,255,1)"
# A card body is white in light mode and roughly #1f1f1f in dark mode. A
# panel tint closer than this to the body colour reads as "no background".
LIGHT_BODY = (255, 255, 255)
DARK_BODY = (31, 31, 31)
MIN_LIGHT_TINT_DISTANCE = 45.0
MIN_DARK_TINT_DISTANCE = 45.0
MIN_BLACK_TEXT_CONTRAST = 7.0
MIN_WHITE_TEXT_CONTRAST = 4.5


def test_every_panel_tint_is_visible_against_the_card_body():
  """Both palettes were once invisible in their own theme (2026-12-10): the
  light tint rgb(232,246,232) sat 34 from a white card — 「白色背景…或是没有
  背景」; the dark tint rgb(24,42,28) sat 13 from the dark card body — switching
  the app to dark mode turned every panel black, 「所有的颜色都没有了」.
  Softness has a floor in BOTH directions."""
  from nemo.cards import PANEL_TINTS
  for name, (light, dark) in PANEL_TINTS.items():
    light_d = _colour_distance(_rgba_rgb(light), LIGHT_BODY)
    dark_d = _colour_distance(_rgba_rgb(dark), DARK_BODY)
    assert light_d >= MIN_LIGHT_TINT_DISTANCE, (
      f"{name} light tint is indistinguishable from a white card ({light_d:.1f})")
    assert dark_d >= MIN_DARK_TINT_DISTANCE, (
      f"{name} dark tint is indistinguishable from a dark card ({dark_d:.1f})")


def test_control_the_old_palette_fails_the_visibility_bound(monkeypatch):
  """Permanent control: the first two palettes were invisible washes in
  their own theme — the very bug these bounds exist for."""
  old = {
    "green": ("rgba(232,246,232,1)", "rgba(24,42,28,1)"),
    "blue": ("rgba(232,241,254,1)", "rgba(26,38,58,1)"),
    "grey": ("rgba(245,246,247,1)", "rgba(38,39,41,1)"),
  }
  from nemo.cards import PANEL_TINTS
  real = dict(PANEL_TINTS)
  monkeypatch.setattr("nemo.cards.PANEL_TINTS", old)
  for name, (light, dark) in old.items():
    assert _colour_distance(_rgba_rgb(light), LIGHT_BODY) < MIN_LIGHT_TINT_DISTANCE
    assert _colour_distance(_rgba_rgb(dark), DARK_BODY) < MIN_DARK_TINT_DISTANCE
  monkeypatch.undo()
  for name, (light, dark) in real.items():
    assert _colour_distance(_rgba_rgb(light), LIGHT_BODY) >= MIN_LIGHT_TINT_DISTANCE
    assert _colour_distance(_rgba_rgb(dark), DARK_BODY) >= MIN_DARK_TINT_DISTANCE


def test_every_panel_tint_keeps_its_theme_s_own_text_readable():
  """Black body text needs a LIGHT background in light mode and white body
  text needs a DARK one in dark mode. Lark's built-in enum colours are
  saturated (the pure green made black text unreadable — 2026-12-06); ours
  are tuned by measured contrast instead of a raw lightness guess."""
  from nemo.cards import PANEL_TINTS
  for name, (light, dark) in PANEL_TINTS.items():
    assert _contrast(light, BLACK) >= MIN_BLACK_TEXT_CONTRAST, (
      f"{name} light tint is too dark for black body text")
    assert _contrast(dark, WHITE) >= MIN_WHITE_TEXT_CONTRAST, (
      f"{name} dark tint is too light for white body text")


def test_a_card_declares_the_panel_tints_it_uses():
  card = build_turn_card("done", body="```panel green\nok\n```", elapsed=1)
  assert card["config"]["update_multi"] is True
  colors = card["config"]["style"]["color"]
  assert set(colors) == {"nemo_bg_green"}
  assert _contrast(colors["nemo_bg_green"]["light_mode"], BLACK) >= 7.0
  assert _contrast(colors["nemo_bg_green"]["dark_mode"], WHITE) >= 4.5


def test_a_card_without_panels_declares_no_custom_colors():
  card = build_turn_card("done", body="plain text", elapsed=1)
  assert "style" not in card["config"]
  assert card["config"]["update_multi"] is True


def test_done_summary_uses_visible_answer_prose_instead_of_the_duration():
  card = build_turn_card(
    "done", body="unused", elapsed=15, has_tool_calls=True,
    body_segments=["```json\n{}\n```", "## **完成**\n看 [记录](https://example.com) 和 `日志`。"])
  assert card["config"]["summary"] == {"content": "完成 看 记录 和 日志。"}
  assert "Worked for 15s" in card["body"]["elements"][0]["content"]


def test_every_panel_tint_a_card_references_is_declared_in_its_config():
  """A background_style token that is not declared renders with NO tint
  (silently), so the config and the elements must agree."""
  body = "```panel violet\na\n```\n\n```panel blue\nb\n```"
  card = build_turn_card("done", body=body, elapsed=1)
  referenced = {
    el["background_style"] for el in card["body"]["elements"]
    if el.get("tag") == "interactive_container"}
  assert referenced == {"nemo_bg_violet", "nemo_bg_blue"}
  assert referenced <= set(card["config"]["style"]["color"])


def test_sections_card_also_declares_its_panel_tints():
  card = build_markdown_card("```panel red\nalert\n```", title="Alerts")
  assert "nemo_bg_red" in card["config"]["style"]["color"]


def test_control_a_fixed_config_loses_the_panel_tints(monkeypatch):
  """Permanent control: reverting _card_config to the old fixed config
  leaves the panel referencing an undeclared tint — it would render with no
  background at all (and dark mode text would be unreadable)."""
  monkeypatch.setattr(
    "nemo.cards._card_config", lambda elements: {"update_multi": True})
  card = build_turn_card("done", body="```panel green\nok\n```", elapsed=1)
  assert "style" not in card["config"]
  panel = next(el for el in card["body"]["elements"]
               if el.get("tag") == "interactive_container")
  assert panel["background_style"] == "nemo_bg_green"



def test_fold_fence_becomes_a_collapsible_panel():
  els = rich_elements(
    "```fold 详细数据\nline one\n\nline two\n```")
  assert len(els) == 1
  el = els[0]
  assert el["tag"] == "collapsible_panel"
  assert el["expanded"] is False
  assert el["header"]["title"] == {"tag": "plain_text", "content": "详细数据"}
  assert "line two" in el["elements"][0]["content"]


def test_fold_title_is_flattened_to_plain_text():
  el = rich_elements("```fold **Bold** `<x>` title\nbody\n```")[0]
  title = el["header"]["title"]
  assert title["tag"] == "plain_text"
  assert title["content"] == "Bold <x> title"


def test_chart_inside_a_panel_is_still_a_chart():
  md = (
    "```panel blue\n"
    "```chart\n"
    '{"type":"line","data":{"values":[{"x":1,"y":2}]},"xField":"x","yField":"y"}\n'
    "```\n"
    "```"
  )
  els = rich_elements(md)
  assert els[0]["tag"] == "interactive_container"
  assert els[0]["elements"][0]["tag"] == "chart"


def test_control_unknown_fence_language_is_never_a_container():
  """Permanent control: only the known kinds open a block. A ```js fence
  must stay an ordinary code block even with rich_elements in play."""
  els = rich_elements("```js\nconsole.log(1)\n```")
  assert len(els) == 1 and els[0]["tag"] == "markdown"
  assert "console.log" in els[0]["content"]


def _table(n):
  return (
    f"| h{n} | v{n} |\n"
    "| --- | --- |\n"
    "| a | 1 |\n"
  )


def _count_tables(md):
  return sum(
    1 for line in md.split("\n")
    if line.lstrip().startswith("| h")
  )


def test_more_than_four_tables_split_into_components():
  """Lark renders at most 4 tables per markdown component and is silent
  about the 5th, so rich_elements splits the block instead."""
  md = "\n".join(_table(i) for i in range(5))
  els = rich_elements(md)
  assert [el["tag"] for el in els] == ["markdown", "markdown"]
  assert [_count_tables(el["content"]) for el in els] == [4, 1]


def test_four_tables_stay_one_component():
  md = "\n".join(_table(i) for i in range(4))
  els = rich_elements(md)
  assert len(els) == 1
  assert _count_tables(els[0]["content"]) == 4


def test_pipe_lines_inside_a_code_fence_are_not_tables():
  md = "\n".join([
    "```",
    *[f"| h{i} | v{i} |" for i in range(6)],
    "```",
  ])
  els = rich_elements(md)
  assert len(els) == 1


def test_text_between_tables_stays_with_the_previous_component():
  """The split happens AT the overflow table, so prose before it keeps its
  own block instead of being dragged into the new one."""
  md = (
    "intro\n" + "\n".join(_table(i) for i in range(4))
    + "\nbetween\n" + _table(9)
  )
  els = rich_elements(md)
  assert len(els) == 2
  assert "between" in els[0]["content"]
  assert els[1]["content"].startswith("| h9")


def test_control_without_the_splitter_five_tables_share_one_component(
    monkeypatch,
):
  """Permanent control: the split (not some other path) is what keeps each
  component at four tables."""
  monkeypatch.setattr(
    "nemo.cards._split_overflow_tables", lambda content: [content])
  els = rich_elements("\n".join(_table(i) for i in range(5)))
  assert len(els) == 1
  assert _count_tables(els[0]["content"]) == 5


def test_a_mismatched_table_delimiter_row_is_normalised_to_the_header():
  """A delimiter row with an extra cell makes GFM/Lark drop the whole table
  (``| 文件 | 内容 |`` over ``| --- | --- | |`` rendered as literal text)."""
  md = "| 文件 | 内容 |\n| --- | --- | |\n| a | b |"
  els = rich_elements(md)
  assert els[0]["content"].splitlines()[1] == "| --- | --- |"


def test_a_short_table_delimiter_row_is_padded_to_the_header():
  md = "| a | b | c |\n| --- |\n| 1 | 2 | 3 |"
  els = rich_elements(md)
  assert els[0]["content"].splitlines()[1] == "| --- | --- | --- |"


def test_a_well_formed_table_is_left_unchanged():
  md = "| a | b |\n| :-- | --: |\n| 1 | 2 |"
  els = rich_elements(md)
  assert els[0]["content"] == md


def test_a_table_inside_a_code_fence_is_not_normalised():
  md = "```\n| a | b |\n| --- | --- | |\n```"
  els = rich_elements(md)
  assert "| --- | --- | |" in els[0]["content"]


def test_an_escaped_pipe_in_a_header_does_not_overcount_cells():
  """``\\|`` is one cell, not a separator; miscounting would pad the
  delimiter row to a width the header never had."""
  md = "| a \\| b | c |\n| --- | --- |\n| 1 | 2 |"
  els = rich_elements(md)
  assert els[0]["content"].splitlines()[1] == "| --- | --- |"


def test_an_even_backslash_run_does_not_hide_a_real_separator():
  """GFM escapes a pipe only after an ODD number of backslashes: ``\\\\|`` is
  an escaped backslash then a real separator. Counting it as escaped would
  shorten a valid 3-cell delimiter and break the table."""
  md = "| a \\\\| b | c |\n| --- | --- | --- |\n| 1 | 2 | 3 |"
  els = rich_elements(md)
  assert els[0]["content"].splitlines()[1] == "| --- | --- | --- |"


def test_a_table_inside_a_tilde_fence_is_not_normalised():
  md = "~~~\n| a | b |\n| --- | --- | |\n~~~"
  els = rich_elements(md)
  assert "| --- | --- | |" in els[0]["content"]


def test_control_without_normalisation_a_mismatched_row_stays_invalid(
    monkeypatch,
):
  """Permanent control: the normaliser is what repairs the row."""
  monkeypatch.setattr(
    "nemo.cards._normalize_table_delimiters", lambda content: content)
  els = rich_elements("| 文件 | 内容 |\n| --- | --- | |\n| a | b |")
  assert els[0]["content"].splitlines()[1] == "| --- | --- | |"


def test_is_card_oversized_counts_nested_elements():
  """A card with >200 components renders empty, so the done-card fallback
  must trigger on element count too — including nested ones."""
  many = [{"tag": "markdown", "content": "x"} for _ in range(MAX_CARD_ELEMENTS)]
  card = {
    "schema": "2.0",
    "body": {"elements": [{
      "tag": "collapsible_panel",
      "header": {"title": {"tag": "plain_text", "content": "t"}},
      "elements": many,
    }]},
  }
  assert is_card_oversized(card) is True
  card["body"]["elements"][0]["elements"] = many[:-1]
  assert is_card_oversized(card) is False


def test_nested_code_fence_does_not_close_the_container():
  """A ```python block inside a fold must not end the fold at its own
  closing fence (the first live demo lost the rest of the fold to this)."""
  md = (
    "```fold 代码\n"
    "```python\n"
    "print(1)\n"
    "```\n"
    "fenced done\n"
    "```"
  )
  els = rich_elements(md)
  assert len(els) == 1
  assert els[0]["tag"] == "collapsible_panel"
  body = els[0]["elements"][0]["content"]
  assert "print(1)" in body
  assert "fenced done" in body


def test_nested_chart_fence_inside_a_panel_renders_the_chart():
  md = (
    "```panel blue\n"
    "```chart\n"
    '{"type":"line","data":{"values":[{"x":1,"y":2}]},"xField":"x","yField":"y"}\n'
    "```\n"
    "```"
  )
  els = rich_elements(md)
  assert len(els) == 1
  assert els[0]["tag"] == "interactive_container"
  assert els[0]["elements"][0]["tag"] == "chart"


def test_container_ends_at_the_first_bare_fence_when_nothing_was_opened():
  """No nested opener → the bare fence is the container's own close."""
  els = rich_elements("```fold T\nbody\n```\nafter")
  assert [el["tag"] for el in els] == ["collapsible_panel", "markdown"]
  assert "after" in els[1]["content"]


# ---------------------------------------------------------------------------
# CardKit entity working card (CARDKIT_PLAN.md Stage A2)
# ---------------------------------------------------------------------------

def test_entity_status_content_joins_banners_in_legacy_order():
  content = entity_status_content(
    status_notice="reading", rate_limit_notice="slow",
    current_tool="Bash")
  assert content == (
    "<font color='blue'>reading</font>  \n"
    "<font color='orange'>slow</font>  \n"
    "`Bash`")


def test_entity_compact_content_is_a_grey_line_or_blank_placeholder():
  assert entity_compact_content("compacting") == (
    "<font color='grey'>compacting</font>")
  assert entity_compact_content("") == " "


def test_entity_status_content_blank_placeholder_when_all_empty():
  # Lark rejects an empty markdown content; " " is the verified blank
  # placeholder (spike3 S01 creates with it, S04 patches it into content).
  assert entity_status_content() == " "
  assert entity_status_content(current_tool="") == " "


@pytest.mark.parametrize("preview", ["hi", "### Heading", "- one\n- two"])
def test_entity_answer_content_preserves_preview_markdown(preview):
  assert entity_answer_content(preview) == preview
  assert entity_answer_content() == " "


def test_thinking_preview_is_a_grey_one_line_tail():
  """The live preview shows the NEWEST thinking while no answer streams.

  Thinking is not the user's markdown: it is flattened to one line, escaped
  (a stray ``<``/``*`` must not leak formatting onto the card) and greyed so
  it cannot be mistaken for the answer. The TAIL is kept — the end of a
  thought is what the model is currently on.
  """
  assert thinking_preview("") == ""
  assert thinking_preview("  \n ") == ""
  # Backticks are dropped: the tail cut can separate a pair, and ONE
  # surviving backtick opens an inline-code span that swallows the rest of
  # the answer line (code review, 2026-12-13).
  assert thinking_preview("looking at `a.py` <b>") == (
    "<font color='grey'>looking at a.py ‹b›</font>")
  assert "`" not in thinking_preview("```py\nx = 1\n```")
  # Newlines collapse: the preview is one line, never a second paragraph.
  assert "\n" not in thinking_preview("line one\n\nline two")
  long = "head " * 100 + "TAIL"
  out = thinking_preview(long)
  assert out.startswith("<font color='grey'>… head")
  assert out.endswith("TAIL</font>")
  assert len(out) <= len("<font color='grey'></font>") + 1 + 160


def test_control_without_the_strip_a_cut_leaves_one_backtick():
  """Permanent control for the backtick strip above.

  The tail cut can land between a code span's opening and closing backtick.
  With the strip switched off the preview carries exactly one, which opens
  an inline-code span that swallows the rest of the preview.
  """
  from nemo import cards as cards_mod

  # The 160-char tail starts INSIDE a code span, so exactly one backtick
  # survives the cut.
  text = "z" * 1000 + "`" + "y" * 100
  out = thinking_preview(text)
  assert "`" not in out
  with mock.patch.object(cards_mod, "_PREVIEW_DROP_CHARS", ""):
    old = cards_mod.thinking_preview(text)
  assert old.count("`") == 1


def test_entity_step_ids_are_positional():
  assert entity_step_id(0) == "step_0"
  assert entity_step_id(42) == "step_42"


def test_entity_step_element_mirrors_the_legacy_tool_line():
  step = ThinkingStep(kind="tool", content="Bash: ls -la")
  el = entity_step_element(3, step)
  assert el["element_id"] == "step_3"
  assert el["text_size"] == "notation"
  assert el["content"] == _render_tool_lines([step])[0]
  assert el["content"] == "<font color='grey'>Bash:</font> ls -la"


def test_entity_step_element_truncates_like_the_legacy_timeline():
  long_text = "x" * 500
  thinking = entity_step_element(
    0, ThinkingStep(kind="thinking", content=long_text))
  assert thinking["content"] == "x" * 197 + "..."
  answer = entity_step_element(
    1, ThinkingStep(kind="answer", content=long_text))
  assert answer["content"] == "x" * 297 + "..."
  short = entity_step_element(
    2, ThinkingStep(kind="thinking", content="fine"))
  assert short["content"] == "fine"


def test_entity_timeline_children_divide_before_every_later_answer():
  steps = [
    ThinkingStep(kind="tool", content="Bash: ls"),
    ThinkingStep(kind="answer", content="first"),
    ThinkingStep(kind="tool", content="Read: x.py"),
    ThinkingStep(kind="answer", content="second"),
  ]
  children = entity_timeline_children(steps)
  # Legacy separates GROUPS with hr and a group starts at each answer, so
  # every answer except a leading one is preceded by a divider.
  assert [c["tag"] for c in children] == [
    "markdown", "hr", "markdown", "markdown", "hr", "markdown"]
  assert [c["element_id"] for c in children if c["tag"] == "markdown"] == [
    "step_0", "step_1", "step_2", "step_3"]


def test_a_leading_answer_gets_no_divider():
  children = entity_timeline_children(
    [ThinkingStep(kind="answer", content="hi")])
  assert [c["tag"] for c in children] == ["markdown"]


def test_entity_timeline_matches_legacy_panel_for_non_tool_steps():
  """Mirror proof: for the kinds the legacy panel renders one entry per
  block (thinking/answer — no coalescing), the entity children carry
  exactly the legacy panel's text, in order, with the same dividers."""
  steps = [
    ThinkingStep(kind="thinking", content="plan the fix"),
    ThinkingStep(kind="answer", content="first answer"),
    ThinkingStep(kind="answer", content="second answer"),
  ]
  legacy = _collapsible_thinking(steps)
  legacy_texts = [el["content"] for el in legacy["elements"]
                  if el["tag"] == "markdown"]
  children = entity_timeline_children(steps)
  entity_texts = [c["content"] for c in children if c["tag"] == "markdown"]
  assert entity_texts == legacy_texts
  assert [c["tag"] for c in children] == [
    "markdown", "hr", "markdown", "hr", "markdown"]
  assert [c["tag"] for c in legacy["elements"]] == [
    "markdown", "hr", "markdown", "hr", "markdown"]


def test_build_entity_working_card_structure():
  card = build_entity_working_card(
    steps=[], current_tool="Bash", chat_id="oc_1")
  assert card["schema"] == "2.0"
  # No header: the old grey "Working..." band repeated what the body shows,
  # and a header can only change via a whole PUT (which collapses the
  # Thinking panel). See test_the_entity_working_card_has_no_header.
  assert "header" not in card
  elements = card["body"]["elements"]
  assert [el.get("element_id") or el["tag"] for el in elements] == [
    TIMELINE_ELEMENT_ID, ANSWER_ELEMENT_ID, STATUS_ELEMENT_ID,
    COMPACT_ELEMENT_ID, "column_set"]
  assert elements[0]["elements"] == []
  assert elements[0]["header"]["title"]["content"] == "Thinking for 0s"
  assert elements[1]["content"] == " "
  assert elements[2]["content"] == "`Bash`"
  # No compaction → the blank placeholder (Lark rejects empty markdown).
  assert elements[3]["content"] == " "
  assert card["config"]["update_multi"] is True


def test_entity_working_card_puts_the_compact_notice_after_thinking():
  """The context-compaction info text renders BELOW the Thinking panel —
  its own element after the timeline, never inside the tool status."""
  card = build_entity_working_card(
    steps=[ThinkingStep(kind="tool", content="Bash: ls")],
    current_tool="Bash",
    compact_notice="🗜 上下文自动压缩中…",
    chat_id="oc_1",
  )
  elements = card["body"]["elements"]
  ids = [el.get("element_id") or el["tag"] for el in elements]
  compact_idx = ids.index(COMPACT_ELEMENT_ID)
  timeline_idx = ids.index(TIMELINE_ELEMENT_ID)
  status_idx = ids.index(STATUS_ELEMENT_ID)
  assert compact_idx > status_idx > timeline_idx
  assert elements[compact_idx]["content"] == (
    "<font color='grey'>🗜 上下文自动压缩中…</font>")
  # The notice is not duplicated in the tool status element.
  assert "压缩" not in elements[status_idx]["content"]
  # Nor inside the Thinking panel's children.
  assert "压缩" not in repr(elements[timeline_idx])


def test_build_entity_working_card_carries_steps_and_questions():
  answered = [AnsweredQuestion(header="Color", answer="blue")]
  pending = PendingQuestion(
    questions=[{"header": "Size", "question": "Pick a size",
                "options": [{"label": "S"}, {"label": "M"}]}],
    nonce="n1")
  card = build_entity_working_card(
    steps=[ThinkingStep(kind="tool", content="Bash: ls")],
    answered_questions=answered, pending_question=pending,
    chat_id="oc_1", stop_action="fork_stop:t1")
  elements = card["body"]["elements"]
  contents = [el.get("content", "") for el in elements]
  assert any("❓ **Color** → ✅ blue" in c for c in contents)
  assert any("❓ **Size**" in c for c in contents)
  timeline = next(el for el in elements
                  if el.get("element_id") == TIMELINE_ELEMENT_ID)
  assert timeline["elements"][0]["element_id"] == "step_0"
  # The stop button routes through the same token as the legacy card.
  stop = elements[-1]
  assert stop["columns"][0]["elements"][0]["value"] == {
    "action": "fork_stop:t1", "chat_id": "oc_1"}


def test_entity_card_shares_the_stop_button_with_legacy():
  entity = build_entity_working_card(chat_id="oc_1")
  legacy = build_turn_card("working", elapsed=5, chat_id="oc_1")
  e_stop = [el for el in entity["body"]["elements"]
            if el["tag"] == "column_set"][0]
  l_stop = [el for el in legacy["body"]["elements"]
            if el["tag"] == "column_set"][0]
  assert e_stop == l_stop


def test_the_entity_working_card_has_no_header():
  """The working card carries no header at all.

  The grey "Working..." title was information-free (the ⏱ clock, current-tool
  line and stop button already say it) and could never carry live text: a
  header change is a whole-card PUT, and a PUT resets the Thinking panel's
  CLIENT-local open state. Removing the header removes that whole risk class
  — there is no title left to escalate. A DONE card has no header either
  (the answer is the content); only failed/aborted states keep a band.
  """
  assert "header" not in build_entity_working_card()
  # The finished card is header-less too, and the legacy working card keeps
  # its escalating one: that card's elapsed time lives in the header (it has
  # no element transport to patch).
  assert "header" not in build_turn_card("done", body="x")
  assert build_turn_card("error", body="x")["header"]["template"] == "red"
  assert len({_elapsed_title(e) for e in (0, 25, 65)}) == 3


def test_the_entity_card_renders_the_native_thinking_panel_collapsed():
  """The working card's Thinking section is the native collapsible_panel,
  declared COLLAPSED by default (the user taps to open). Its client-local
  state survives the ops this transport emits — element PATCHes and
  appends — because nothing rebuilds the card mid-turn."""
  steps = [ThinkingStep("tool", "Read: a.py")]

  def _panel(card):
    return next(el for el in card["body"]["elements"]
                if el.get("tag") == "collapsible_panel")

  live = _panel(build_entity_working_card(steps=steps))
  done = _panel(build_turn_card("done", body="answer", steps=steps))
  assert live["element_id"] == TIMELINE_ELEMENT_ID
  assert live["expanded"] is False
  assert done["expanded"] is False
  assert [el["element_id"] for el in live["elements"]] == ["step_0"]
  # The legacy working card must declare its panel OPEN: it is PATCHed
  # whole on every refresh (no client state can survive that), so open is
  # the only readable declaration there.
  assert _panel(build_turn_card("working", steps=steps))["expanded"] is True


def test_a_stale_card_is_one_grey_pointer_note():
  """A card this process abandoned is retired to a one-line pointer.

  It carries no header and no interactivity — just the grey note telling
  the reader the result is on the new card below, so the chat never keeps
  a frozen "Working…" render above a done one.
  """
  card = build_stale_card("entity degraded")
  assert "header" not in card
  elements = card["body"]["elements"]
  assert len(elements) == 1
  assert elements[0]["tag"] == "markdown"
  assert "已失效" in elements[0]["content"]
  assert elements[0]["content"].startswith("<font color='grey'>")
  # The internal reason stays in the log; it must not leak onto the card.
  assert "entity degraded" not in elements[0]["content"]
  # One line: an inline <font> cannot span a paragraph break.
  assert "\n" not in elements[0]["content"]
