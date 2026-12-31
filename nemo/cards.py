"""Unified turn card — one Card V2 per turn, evolving via PATCH.

Lifecycle:
  1. Working phase  — grey header (legacy; the entity card has none),
                      current action inline, unified thinking timeline in
                      collapsible
  2. Done phase     — NO header (the answer is the content), final response
                      inline, thinking timeline in collapsible
  3. Error phase    — red header, error inline, thinking in collapsible

All phases update the SAME message via Lark PATCH API.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .lark.livecodes import Preview, preview_text as preview_visualization
from .types import JsonObject, JsonValue


# The inline thinking timeline is trimmed (oldest entries dropped first) to
# this many characters so a very long turn — hundreds of thinking/tool steps,
# which for a done card collapse into a SINGLE uncapped group — cannot blow
# the Lark card size limit. The full, uncapped timeline is attached as a .md
# file by the done-card path when this trim kicks in, so no detail is lost.
# See _update_done_card_with_fallback in agent.py.
TIMELINE_CHAR_BUDGET = 18000

# Lark Card V2 content (the JSON string sent in the `content` field) has a
# hard size limit (~30 KB). A card that exceeds it is accepted by Lark with
# code=0 but renders an EMPTY body — no exception is raised — so callers must
# detect oversize proactively rather than rely on update_card to fail. Leave
# margin under the documented 30 KB ceiling.
LARK_CARD_BYTE_LIMIT = 28000
# A card also renders at most 200 components; past that Lark renders nothing
# and reports success, so is_card_oversized() checks this too.
MAX_CARD_ELEMENTS = 200
_TEXT_TAGS = frozenset({"plain_text", "lark_md"})

# Card V2's native `chart` component renders a VChart spec. A reply can put
# one in a ```chart fenced block; rich_elements() turns it into the real
# component (a bad spec falls back to a plain code block rather than being
# dropped silently).
CHART_TYPES = frozenset({
  "line", "area", "bar", "pie", "common", "funnel", "scatter", "radar",
  "linearProgress", "circularProgress", "wordCloud",
})
MAX_CHARTS_PER_CARD = 5        # Lark's documented recommendation
MAX_CHART_SPEC_BYTES = 8000    # leaves room under LARK_CARD_BYTE_LIMIT
# Lark renders at most four tables in ONE markdown component; what happens
# to a fifth is unspecified (the docs only say "at most four"). rich_elements
# splits a chunk into several markdown components instead, so the tables
# render natively rather than being silently dropped.
MAX_TABLES_PER_MARKDOWN = 4

# Containers a reply can author directly. ```chart is a native chart;
# ```panel <colour> is an interactive_container (a tinted block of text);
# ```fold <title> is a collapsible_panel.
_RICH_FENCE_KINDS = frozenset({"chart", "panel", "fold"})
# Lark's card colour enum, used by panel backgrounds and <font color=…>.
CARD_COLORS = frozenset({
  "blue", "wathet", "turquoise", "green", "yellow", "orange", "red",
  "carmine", "violet", "purple", "indigo", "grey", "neutral",
})
# Panel backgrounds are OUR tints rather than the enum values: the saturated
# enums (green/red/blue…) render as solid fills that the default dark text
# disappears into (2026-12-06, first live demo — "纯绿色" + black text).
# Each tint is declared for BOTH themes via config.style.color, so the panel
# stays a light wash in light mode and a dark wash in dark mode.
#
# The wash must still be a VISIBLE wash, in BOTH themes. Two separate
# incidents (2026-12-10): the light tints were so pale (green was
# rgba(232,246,232), distance 34 from a white card) that a panel read as a
# white block with no background — 「白色背景…或是没有背景」; and the dark
# tints were so close to the dark card body (#1f1f1f) that switching the app
# to dark mode turned EVERY panel black — 「所有的颜色都没有了」. A tint is
# therefore bounded from both sides: far enough from the body colour to be
# seen (distance >= 45), and still readable (black text on light tints, white
# text on dark ones — WCAG contrast, not a raw luminance guess).
# tests/test_cards.py pins all four bounds so "make it softer" cannot silently
# erase the panel again in either theme.
PANEL_TINTS: dict[str, tuple[str, str]] = {
  "blue": ("rgba(211,227,253,1)", "rgba(40,60,104,1)"),
  "wathet": ("rgba(207,237,251,1)", "rgba(34,64,90,1)"),
  "turquoise": ("rgba(210,240,238,1)", "rgba(24,80,76,1)"),
  "green": ("rgba(215,239,218,1)", "rgba(36,96,50,1)"),
  "yellow": ("rgba(253,240,200,1)", "rgba(86,74,26,1)"),
  "orange": ("rgba(253,224,204,1)", "rgba(96,56,24,1)"),
  "red": ("rgba(251,213,213,1)", "rgba(100,40,40,1)"),
  "carmine": ("rgba(251,211,227,1)", "rgba(96,32,58,1)"),
  "violet": ("rgba(230,212,253,1)", "rgba(66,44,100,1)"),
  "purple": ("rgba(223,213,253,1)", "rgba(60,42,100,1)"),
  "indigo": ("rgba(216,223,253,1)", "rgba(40,50,100,1)"),
  "grey": ("rgba(224,227,232,1)", "rgba(64,66,70,1)"),
  "neutral": ("rgba(224,227,232,1)", "rgba(64,66,70,1)"),
}
_PANEL_STYLE_NAMES = frozenset(f"nemo_bg_{name}" for name in PANEL_TINTS)
# Containers may nest five deep in Lark; two is plenty and keeps a malformed
# reply from building a deep tree (the card renderer dislikes it).
_MAX_RICH_DEPTH = 2

# Injected into every adapter's agent prompt so the model knows what the card
# can actually render. Kept here, next to rich_elements(), so the syntax the
# prompt promises and the syntax the parser accepts cannot drift apart.
CARD_RENDERING_HINT = (
  "Your reply renders as a Lark Card V2. A fenced ```chart block whose body "
  "is a VChart JSON spec becomes a REAL chart — use it to report numbers "
  "over time or compare categories:\n"
  "```chart\n"
  '{"type":"line","data":{"values":[{"day":"Mon","n":3},{"day":"Tue","n":5}]},'
  '"xField":"day","yField":"n"}\n'
  "```\n"
  "Types: line, area, bar, pie, funnel, radar, scatter, common, "
  "linearProgress, circularProgress, wordCloud. line/area/bar/scatter read "
  "xField + yField; pie/funnel/radar/progress read categoryField + "
  "valueField; wordCloud reads nameField + valueField. Pie is for "
  "proportions of a whole: a DONUT needs BOTH radii as 0-1 decimals — "
  '"outerRadius":0.9 plus "innerRadius" (0.3 small hole, 0.6 wide ring). '
  "A lone innerRadius is degenerate against VChart's ~0.6 default outer "
  "and renders as NOTHING. Omit both for a SOLID pie; slices need short "
  "names since labels sit outside. A horizontal bar adds "
  '"direction":"horizontal". A chart title is "title":{"text":"…"} — an '
  'object; a bare string title fails the chart. Use a palette array such as '
  '"color":["#E65A50"] or omit color. Optional wrapper '
  '{"chart_spec":{...},"aspect_ratio":"4:3"}. At most 5 charts per reply.\n'
  "Two more fences render as containers:\n"
  "```panel blue\n"
  "callout text on a tinted background\n"
  "```\n"
  "(colour: blue, wathet, turquoise, green, yellow, orange, red, violet, "
  "purple, indigo, grey — theme-aware, so body text stays readable)\n"
  "```fold 详细数据\n"
  "long detail, collapsed until tapped\n"
  "```\n"
  "Containers are FENCES ONLY: <panel> / <fold> tags arrive as literal "
  "text. The one inline tag to use is "
  "<font color='red'>失败 3 次</font> (also green, grey, blue, orange) for "
  "a key number or status word — it is what makes a card readable at a "
  "glance, so reach for it for every result or exception. Never write "
  "<text_tag> or <span>: some clients do not know text_tag and print the "
  "whole tag as literal text on the card. Never wrap a <font> tag (or any "
  "inline tag) in backticks or a code block: inside code Lark prints the "
  "tag as literal text instead of styling it — the tag must sit bare in "
  "prose. Never let a font tag span a blank line.\n"
  "Inline Markdown images require an uploaded Feishu image key. To show a "
  "local image, send it with the available image tool and describe it in the "
  "reply. Keep local paths out of Markdown image syntax.\n"
  "For local files, give the filename and save location in plain text. "
  "Use inline code for paths and source locations, for example `src/app.py:42`. "
  "Avoid local Markdown links and :codex-file-citation directives in Lark. "
  "When the user asks for a file in Lark, use an available attachment tool "
  "and confirm delivery after it succeeds.\n"
  "Markdown tables need the | --- | separator row after the header; one "
  "markdown block renders at most 4 tables (we split the rest "
  "automatically)."
)

if TYPE_CHECKING:
  from .channel import AnsweredQuestion, PendingQuestion


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class ToolRecord:
  """One tool invocation recorded during a turn."""
  name: str
  summary: str
  ts: float = field(default_factory=time.time)


@dataclass
class ThinkingStep:
  """One entry in the unified thinking timeline."""
  kind: str       # "thinking" | "tool" | "reasoning" | "answer"
  content: str    # text content or tool summary


WORKING_TITLES = [
  (0, "Working..."),
  (20, "Working hard..."),
  (40, "Working really hard..."),
  (60, "Working super hard..."),
  (90, "Working incredibly hard..."),
  (120, "Working unreasonably hard..."),
]


def _elapsed_title(elapsed: int) -> str:
  title = "Working..."
  for threshold, t in WORKING_TITLES:
    if elapsed >= threshold:
      title = t
  return title


def _elapsed_text(elapsed: int) -> str:
  if elapsed < 60:
    return f"{elapsed}s"
  return f"{elapsed // 60}m {elapsed % 60}s"


def turn_duration_title(
  elapsed: int, *, has_tool_calls: bool, finished: bool = False,
) -> str:
  if has_tool_calls:
    verb = "Worked" if finished else "Working"
  else:
    verb = "Thought" if finished else "Thinking"
  return f"{verb} for {_elapsed_text(elapsed)}"


def timeline_header(title: str) -> JsonObject:
  return {"title": {"tag": "plain_text", "content": title}}


def _usage_text(usage: JsonObject) -> str:
  """One-line PER-TURN token breakdown shown on the done card.

  Reads the unified schema every adapter normalizes into (turn.canonical_usage)
  so Claude / Codex / OpenCode show the same five figures with the same meaning
  — all per-turn, none session-cumulative. Returns "" only when no usage was
  reported (the card then omits the line).
  """
  if not usage:
    return ""

  def _n(key: str) -> int:
    value = usage.get(key)
    if isinstance(value, bool):
      return 0
    if isinstance(value, (int, float)):
      return int(value)
    return 0

  # Compact labels (the grey note line is tight). The four buckets already
  # carry all the signal — i / cr / cw / o are disjoint per Anthropic's
  # contract, so their sum is just arithmetic and not informative on its own.
  # cw is omitted when 0 (Codex never has it; would be pure noise every turn).
  cw = _n("cache_creation_input_tokens")
  parts = [
    f"i {_n('input_tokens'):,}",
    f"cr {_n('cache_read_input_tokens'):,}",
  ]
  if cw:
    parts.append(f"cw {cw:,}")
  parts.append(f"o {_n('output_tokens'):,}")
  return " · ".join(parts)


# ---------------------------------------------------------------------------
# Monitor cadence
# ---------------------------------------------------------------------------

# `sleep 20`, `sleep 0.5`, `sleep 5s`, `sleep 2m` … — the Monitor tool has no
# interval parameter, the wait lives in the shell command it runs.
_SLEEP_RE = re.compile(r"\bsleep\s+([0-9]+(?:\.[0-9]+)?)(ms|[smh])?\b")
_SLEEP_UNIT_SECONDS = {"ms": 0.001, "": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}


def _duration_text(seconds: float) -> str:
  """Human duration: 5 秒 / 20 秒 / 15 分钟 / 2 小时 (no trailing .0)."""
  if seconds < 1:
    return f"{seconds * 1000:.0f} 毫秒"
  if seconds < 60:
    return f"{seconds:g} 秒"
  if seconds < 3600:
    return f"{seconds / 60:g} 分钟"
  return f"{seconds / 3600:g} 小时"


def monitor_cadence(command: str, timeout_ms: int = 0) -> str:
  """One-line description of a Monitor's rhythm, '' when nothing is known.

  Uses the LAST `sleep` in the command: inside a poll loop (`while true; do …
  sleep 20; done`, `until …; do sleep 5; done`) that is the interval, whereas
  an earlier sleep is usually a one-off wait before the loop starts. The
  timeout is the tool's own cap on how long the watch may run.
  """
  parts: list[str] = []
  matches = _SLEEP_RE.findall(command or "")
  if matches:
    value, unit = matches[-1]
    seconds = float(value) * _SLEEP_UNIT_SECONDS[unit]
    if seconds > 0:
      parts.append(f"每 {_duration_text(seconds)}检查一次")
  if timeout_ms and timeout_ms > 0:
    parts.append(f"最长 {_duration_text(timeout_ms / 1000)}")
  return " · ".join(parts)


# ---------------------------------------------------------------------------
# Tool summary extraction
# ---------------------------------------------------------------------------

def tool_use_summary(tool_name: str, tool_input: JsonObject) -> str:
  """Build a short label for a tool call. Format: `{Type}: {detail}`.

  Type prefix lets _collapsible_thinking group consecutive same-type calls.
  """
  if tool_name == "Bash":
    desc = tool_input.get("description", "")
    cmd = tool_input.get("command", "")
    label = desc or cmd
    if len(label) > 60:
      label = label[:57] + "..."
    return f"Bash: {label}"

  if tool_name in ("Edit", "Write"):
    fp = tool_input.get("file_path", "")
    name = os.path.basename(fp) if fp else "file"
    return f"{tool_name}: {name}"

  if tool_name == "Read":
    fp = tool_input.get("file_path", "")
    name = os.path.basename(fp) if fp else "file"
    return f"Read: {name}"

  if tool_name in ("Glob", "Grep"):
    pattern = tool_input.get("pattern", "")
    if len(pattern) > 40:
      pattern = pattern[:37] + "..."
    return f"{tool_name}: {pattern}"

  if tool_name in ("Agent", "Task"):
    desc = tool_input.get("description", "")
    return f"Agent: {desc}" if desc else "Agent"

  if tool_name == "Skill":
    name = tool_input.get("skill", "")
    return f"Skill: {name}" if name else "Skill"

  return tool_name


# ---------------------------------------------------------------------------
# Card V2 builders
# ---------------------------------------------------------------------------

def _sanitize_markdown_keep_newlines(text: str) -> str:
  """Flatten markdown tables into bullet-like lines, preserving newlines.

  Lark cards have a hard limit (~3) on tables per card. Convert table
  rows to `col1 · col2 · col3` text so they still read naturally.
  """
  lines = []
  for line in text.split("\n"):
    stripped = line.lstrip()
    if stripped.startswith("|") or set(stripped.replace(" ", "").replace("|", "")) <= {"-", ":"}:
      cells = [c.strip() for c in stripped.strip("|").split("|")]
      cells = [c for c in cells if c and not set(c) <= {"-", ":"}]
      if cells:
        lines.append(" · ".join(cells))
    else:
      lines.append(line)
  return "\n".join(lines)


def _sanitize_markdown(text: str) -> str:
  """Same as above but collapses newlines (for inline truncated rendering)."""
  text = _normalize_file_references(_normalize_markdown_images(text))
  return " ".join(_sanitize_markdown_keep_newlines(text).split("\n"))


def _escape_md(text: str) -> str:
  """Escape markdown special chars that would break rendering."""
  # Lark markdown escapes < and > to &lt;/&gt; inside code blocks which looks
  # ugly. Replace with visually similar chars for patterns like `<<<<<<<`.
  return text.replace("<", "‹").replace(">", "›").replace("*", "\\*")


# ---------------------------------------------------------------------------
# Rich reply blocks — ```chart fences become native Card V2 components
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

_FONT_TAG_RE = re.compile(r"<font\b[^>]*>|</font\s*>", re.IGNORECASE)

# Lark's markdown parses a small, fixed set of HTML-ish inline tags; anything
# else in a reply is shown verbatim, which a user cannot tell apart from
# prose. We do NOT rewrite those tags — a whitelist rewrite would have to
# guess at Lark's own inline vocabulary (<at>, <person>, <local_datetime>,
# <link>), and mangling a legitimate one is a worse failure than showing a
# stray <b>. Measured incidence of leaked formatting HTML was 0 over 477
# sessions / 60 days, so the cheap guard is to NAME it in the log and build a
# converter only if the data ever shows up (2026-12-09).
_LARK_INLINE_TAGS = frozenset({"font", "at"})
_HTML_TAG_SCAN_RE = re.compile(r"<\s*/?\s*([A-Za-z][A-Za-z0-9-]*)\b[^<>]*>")
_INLINE_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")

# One exception to "never rewrite a foreign tag": a model that has just
# written <font>/<text_tag> sometimes substitutes a familiar HTML element and
# writes <span text_tag='green'>…</span> (2026-12-11). `span` means nothing to
# Lark, so both tags ship literally. This form is unambiguous — no author
# writes a `text_tag=` attribute on a <span> except by mistake — and unlike a
# general HTML whitelist it cannot mangle a legitimate tag, so it is repaired
# here instead of only warned about.
_MANGLED_TEXT_TAG_RE = re.compile(
  r"<span\s+text_tag\s*=\s*(['\"])([A-Za-z0-9_]+)\1\s*>(.*?)</span\s*>",
  re.IGNORECASE,
)


def _mangled_text_tag_replacement(match: re.Match[str]) -> str:
  return f"<text_tag color='{match.group(2)}'>{match.group(3)}</text_tag>"


def _normalize_mangled_text_tag(text: str) -> str:
  """Repair ``<span text_tag='c'>…</span>`` into a real ``<text_tag>``.

  Inline code spans are exempt, exactly as in :func:`_foreign_html_tags`: a
  message *documenting* the mangled form inside backticks must keep showing
  the syntax verbatim, not have its example silently rewritten.
  """
  parts: list[str] = []
  last = 0
  for span in _INLINE_CODE_SPAN_RE.finditer(text):
    parts.append(_MANGLED_TEXT_TAG_RE.sub(
      _mangled_text_tag_replacement, text[last:span.start()]))
    parts.append(span.group(0))
    last = span.end()
  parts.append(_MANGLED_TEXT_TAG_RE.sub(
    _mangled_text_tag_replacement, text[last:]))
  return "".join(parts)


# <text_tag> is a NEWER inline tag than <font>. A client that renders the
# grey <font> footnote on every card but does not know <text_tag> prints the
# whole tag verbatim — measured 2026-12-13 (oc_623b…): a Done card showed
# ``<text_tag color='red'>流传的 IPO 信息均不属实</text_tag>`` literally,
# while the grey ``<font>`` byline on the same card rendered. So text_tag is
# rewritten to <font> at build time: the chip loses its background but keeps
# its colour, and no client can leak the markup. <font> is the oldest inline
# tag Lark renders, and it takes the card colour enum (plus `default`).
_TEXT_TAG_PAIR_RE = re.compile(
  r"<text_tag\b([^>]*)>((?:(?!<text_tag\b).)*?)</text_tag\s*>",
  re.IGNORECASE | re.DOTALL,
)
_TEXT_TAG_OPEN_RE = re.compile(r"<text_tag\b[^>]*>", re.IGNORECASE)
#: The close's `>` may be missing (a model that dropped it); `</text_tag` is
#: unambiguous, so the markup goes and the text stays.
_TEXT_TAG_CLOSE_RE = re.compile(r"</text_tag\s*>?", re.IGNORECASE)
_FONT_OPEN_RE = re.compile(r"<font\b([^>]*)>", re.IGNORECASE)
#: Inline tag markup to remove wholesale where ONLY text can be shown
#: (a collapsible_panel's plain_text title).
_INLINE_TAG_STRIP_RE = re.compile(
  r"</?(?:font|text_tag|span)\b[^>]*>", re.IGNORECASE)
_COLOR_ATTR_RE = re.compile(
  r"\bcolor\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([A-Za-z0-9_#-]+))",
  re.IGNORECASE,
)
#: Colour names <font> accepts: the card colour enum plus ``default``.
_FONT_COLORS = CARD_COLORS | {"default"}


def _attr_color(attrs: str) -> str:
  """The ``color='x'`` value in a tag's attributes, '' when absent."""
  match = _COLOR_ATTR_RE.search(attrs)
  if not match:
    return ""
  value = match.group(1) or match.group(2) or match.group(3) or ""
  return value.strip().lower()


def _font_color(colour: str) -> str:
  """Clamp a colour to one <font> renders; unknown values fall back to grey."""
  if colour == "gray":
    return "grey"
  return colour if colour in _FONT_COLORS else "grey"


def _text_tag_to_font(match: re.Match[str]) -> str:
  colour = _font_color(_attr_color(match.group(1)))
  body = match.group(2)
  if colour == "default":
    return body
  return f"<font color='{colour}'>{body}</font>"


def _font_open_rewrite(match: re.Match[str]) -> str:
  colour = _attr_color(match.group(1))
  if not colour:
    return match.group(0)
  fixed = _font_color(colour)
  return match.group(0) if fixed == colour else f"<font color='{fixed}'>"


def _rewrite_inline_tags(segment: str) -> str:
  text = _TEXT_TAG_PAIR_RE.sub(_text_tag_to_font, segment)
  # An unpaired text_tag can only leak its markup. Drop the tag, keep the
  # text — the same trade the container salvage makes for an unclosed frame.
  if _TEXT_TAG_OPEN_RE.search(text) or _TEXT_TAG_CLOSE_RE.search(text):
    text = _TEXT_TAG_CLOSE_RE.sub("", _TEXT_TAG_OPEN_RE.sub("", text))
  return _FONT_OPEN_RE.sub(_font_open_rewrite, text)


def _normalize_inline_tags(chunk: str) -> str:
  """Convert inline tags some clients do not render into ones all do.

  Inline code spans are skipped, as in :func:`_normalize_mangled_text_tag`:
  there the author is showing the syntax, not formatting with it.
  """
  parts: list[str] = []
  last = 0
  for span in _INLINE_CODE_SPAN_RE.finditer(chunk):
    parts.append(_rewrite_inline_tags(chunk[last:span.start()]))
    parts.append(span.group(0))
    last = span.end()
  parts.append(_rewrite_inline_tags(chunk[last:]))
  return "".join(parts)


def _normalize_rich_inline_tags(text: str) -> str:
  """Normalise inline tags across the text, leaving fenced code untouched."""
  return "\n".join(
    chunk if inside else _normalize_inline_tags(chunk)
    for inside, chunk in _outside_fences(text))


def _normalize_inline_html(text: str) -> str:
  """Repair and downgrade inline HTML to tags every supported client renders."""
  return _normalize_rich_inline_tags(_normalize_mangled_text_tag(text))


def _foreign_html_tags(text: str) -> list[str]:
  """HTML-ish tag names Lark will render verbatim, in first-seen order.

  Tags we emit on purpose are exempt, and so are ``panel``/``fold`` (the
  normaliser already reports a malformed one). Inline code spans are exempt:
  there the author is showing the syntax, not formatting with it.
  """
  text = "\n".join(
    chunk for inside, chunk in _outside_fences(text) if not inside)
  text = _INLINE_CODE_SPAN_RE.sub("", text)
  found: list[str] = []
  for match in _HTML_TAG_SCAN_RE.finditer(text):
    name = match.group(1).lower()
    if name in _LARK_INLINE_TAGS or name in ("panel", "fold"):
      continue
    if name not in found:
      found.append(name)
  return found


#: Inline tags a model writes deliberately. Inside an inline code span Lark
#: prints them verbatim, so a span containing one is almost always a model
#: that wrapped its own <font> in backticks (2026-12-17: a Done card showed
#: `<font color='green'>1984 passed</font>` literally). The parser keeps such
#: spans verbatim on purpose (a message documenting the syntax must keep its
#: example), so this only WARNS in the log — the prompt line tells the model
#: not to wrap tags in code in the first place.
_STYLED_TAG_IN_CODE_RE = re.compile(
  r"`[^`\n]*<\s*/?\s*(?:font|text_tag)\b[^`\n]*`", re.IGNORECASE)

def _styled_tags_in_code_spans(text: str) -> bool:
  """True when an inline code span (outside fences) contains a styled tag."""
  outside = "\n".join(
    chunk for inside, chunk in _outside_fences(text) if not inside)
  return bool(_STYLED_TAG_IN_CODE_RE.search(outside))

# The canonical block syntax is a fence, but the prompt also teaches INLINE
# HTML (<font color=…>, <text_tag>), and a model that has just written those
# naturally generalises to a tag-formed block:
#
#   <panel blue>
#   text
#   </panel>
#
# which has no meaning to Lark and shipped as literal text (2026-12-09,
# oc_9d7ad8e2…: a 132.45 mm callout the user expected in a Panel). Accept the
# tag form as a compatibility alias rather than relying on the model to
# remember which of the two syntaxes is "real".
#
# This is INPUT tolerance only: the block is rewritten into the fence the
# parser already handles, so what reaches Lark is still a Card V2
# interactive_container with a declared tint. A regex would do for the flat
# case, but it cannot match nested tags (the outer close would end the inner
# block) and a DOTALL body can swallow an arbitrarily large region, so this
# is a small line-stack instead — same reason the fence splitter is one.
# The closing ``>`` is optional: a model that generalises to the tag form
# drops it now and then (2026-12-10, oc_623b670a…: ``<fold 完整模型清单``
# with no ``>`` leaked the block onto the card as bare text, and the log
# carried only the orphan ``</fold>``). A close tag of the same kind is
# what confirms the intent; an unclosed frame still comes back as the
# author's literal text, so the tolerance costs nothing when no close
# ever arrives. Text may share the line with the tag on either side
# (``<panel green>正文`` opens a multi-line block; ``</panel>：后面还有话``
# closes one) — that prose is carried into / out of the block rather than
# left glued to the tag.
_OPEN_CONTAINER_TAG_RE = re.compile(
  r"^[ \t]*<(panel|fold)(?:[ \t]+([^<>]*))?[ \t]*>?[ \t]*(.*)$", re.IGNORECASE)
_CLOSE_CONTAINER_TAG_RE = re.compile(
  r"^[ \t]*</(panel|fold)[ \t]*>[ \t]*(.*)$", re.IGNORECASE)
# A tag pair sharing its line with prose: ``<panel green>…</panel>：后面还有话``.
# The line-anchored patterns above only accept a tag standing alone, so this
# shape used to fall through as literal text — the user saw the raw
# ``<panel green>`` on the card (2026-12-11, oc_9d7ad8e2…). The body may hold
# inline HTML (a ``<font>`` highlight), which the old one-line pattern
# refused, so match it loosely and split the surrounding prose into its own
# lines before the fence.
_INLINE_CONTAINER_TAG_RE = re.compile(
  r"<(panel|fold)(?:[ \t]+([^<>]*?))?[ \t]*>(.*?)</\1[ \t]*>", re.IGNORECASE)


def _fence_lang(line: str) -> str:
  """Language of an opening code fence, '' for a bare fence, or None."""
  stripped = line.strip()
  if not stripped.startswith("```"):
    return None
  return stripped[3:].strip().lower()


def _split_rich_fences(text: str) -> list[tuple[str, str, str]]:
  """Split text into (kind, info, payload) chunks.

  kind is "markdown", "chart", "panel" or "fold". ``info`` is whatever
  follows the language token on the opening fence (a panel colour, a fold
  title). Only a line that IS a recognized opener starts a block, and an
  unclosed block falls back to markdown, so ordinary code blocks pass
  through untouched. A language-tagged fence INSIDE a container (a
  ```python block in a fold) is tracked so its closing fence does not end
  the container early.
  """
  chunks: list[tuple[str, str, str]] = []
  md: list[str] = []
  kind: str | None = None
  info = ""
  opener = ""
  body: list[str] = []
  inner = 0

  for line in text.split("\n"):
    if kind is None:
      lang = _fence_lang(line)
      if lang:
        parts = line.strip()[3:].split(maxsplit=1)
        head = parts[0].strip().lower()
        if head in _RICH_FENCE_KINDS:
          if md:
            chunks.append(("markdown", "", "\n".join(md)))
            md = []
          kind = head
          info = parts[1].strip() if len(parts) > 1 else ""
          opener = line
          body = []
          inner = 0
          continue
      md.append(line)
    else:
      stripped = line.strip()
      if not stripped.startswith("```"):
        body.append(line)
      elif stripped == "```":
        if inner:
          # A ```python (etc.) fence opened inside the container; this bare
          # fence closes THAT block, not the container.
          inner -= 1
          body.append(line)
        else:
          chunks.append((kind, info, "\n".join(body)))
          kind = None
      else:
        inner += 1
        body.append(line)
  if kind is not None:  # unclosed block — it was never a rich block
    md.append(opener.rstrip())
    md.extend(body)
  if md:
    chunks.append(("markdown", "", "\n".join(md)))
  return chunks


def _outside_fences(text: str) -> list[tuple[bool, str]]:
  """Split text into (inside_a_code_fence, chunk) runs, in order.

  Joining the chunks back with "\\n" reproduces ``text`` exactly, so a
  rewrite applied to the ``False`` runs cannot disturb code blocks.
  """
  segments: list[tuple[bool, list[str]]] = []
  fence = False
  for line in text.split("\n"):
    if line.strip().startswith("```"):
      if fence:
        segments[-1][1].append(line)
        fence = False
      else:
        segments.append((True, [line]))
        fence = True
      continue
    if not segments or segments[-1][0] != fence:
      segments.append((fence, []))
    segments[-1][1].append(line)
  return [(kind, "\n".join(lines)) for kind, lines in segments]


_MARKDOWN_TARGET = r"<[^>\n]*>|(?:[^()\n]|\([^()\n]*\))*"
_MARKDOWN_IMAGE_RE = re.compile(
  rf"{_INLINE_CODE_SPAN_RE.pattern}|"
  r"(?<!\\)!\[(?P<alt>[^\]\n]*)\]"
  rf"\((?P<target>{_MARKDOWN_TARGET})\)")
_LARK_IMAGE_KEY_RE = re.compile(r"img_[A-Za-z0-9_-]+")


def _normalize_markdown_images(text: str, *, as_text: bool = False) -> str:
  """Keep uploaded image keys; show other image references as captions."""
  if "![" not in text:
    return text

  def _caption(match: re.Match[str]) -> str:
    target = match["target"]
    if target is None:  # inline code example
      return match[0]
    if not as_text and _LARK_IMAGE_KEY_RE.fullmatch(target.strip()):
      return match[0]
    alt = match["alt"].strip()
    return f"{alt}（图片未嵌入）" if alt else "（图片未嵌入）"

  return "\n".join(
    chunk if inside else _MARKDOWN_IMAGE_RE.sub(_caption, chunk)
    for inside, chunk in _outside_fences(text))


_CODEX_FILE_CITATION = ":codex-file-citation"
_CODEX_CITATION_OPEN = rf"{_CODEX_FILE_CITATION}(?:\[codex-file-citation\])?\{{"
_CITATION_QUOTED = r'"(?:\\[^\n]|[^"\\\n])*"' r"|'(?:\\[^\n]|[^'\\\n])*'"
_CITATION_VALUE = rf"{_CITATION_QUOTED}|[^\s{{}}\"']+"
_CITATION_ATTRIBUTE_RE = re.compile(rf"(?P<key>\w+)\s*=\s*(?P<value>{_CITATION_VALUE})")
_FILE_REFERENCE_RE = re.compile(
  r"(?<!`)(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`)"
  r"|\\[\[!:]"  # Escaped markup is literal.
  rf"|(?P<image>!)?\[(?:\\[^\n]|[^\]\\\n])*\]\((?P<target>{_MARKDOWN_TARGET})\)"
  # Skip braces inside quoted attributes, such as a filename containing }.
  rf"|{_CODEX_CITATION_OPEN}(?P<citation>(?:[^{{}}\"'\n]|{_CITATION_QUOTED})*)\}}"
)
_LOCAL_LINK_TARGET_RE = re.compile(
  r"(?:/(?!/)|~/|\.{1,2}/|[A-Za-z]:[/\\]|\\\\|file:|sandbox:/)", re.IGNORECASE)
_PARTIAL_CITATION_RE = re.compile(
  rf"{_CODEX_CITATION_OPEN}[^}}\n]*\Z|(?P<prefix>:codex-file[-a-z]*)\Z")


def _reference_as_code(value: str) -> str:
  ticks = "`" * (1 + max((len(run) for run in re.findall(r"`+", value)), default=0))
  if len(ticks) > 1:
    return f"{ticks} {value} {ticks}"
  return f"`{value}`"


def _normalize_file_references(text: str, *, streaming: bool = False) -> str:
  """Render local file references as copyable text outside code examples."""
  if "](" not in text and ":codex-file" not in text:
    return text

  def replace(match: re.Match[str]) -> str:
    if (target := match["target"]) is not None and match["image"] is None:
      path = target.strip().removeprefix("<").removesuffix(">").strip()
      if _LOCAL_LINK_TARGET_RE.match(path):
        return _reference_as_code(path)
    if (citation := match["citation"]) is not None:
      attributes = {}
      for attribute in _CITATION_ATTRIBUTE_RE.finditer(citation):
        value = attribute["value"]
        if value.startswith(('"', "'")):
          quote = value[0]
          value = value[1:-1].replace(f"\\{quote}", quote)
        attributes[attribute["key"]] = value
      if path := attributes.get("path", "").strip():
        if attributes.get("purpose") == "output":
          path = path.replace("\\", "/").rsplit("/", 1)[-1] or path
        elif (line := attributes.get("line_range_start", "")).isdigit():
          path = f"{path}:{line}"
        return _reference_as_code(path)
    return match[0]

  def normalize(chunk: str) -> str:
    # Match known syntax as a whole, including protected spans, before
    # suppressing a pending directive at the end of a live answer.
    if streaming and (partial := _PARTIAL_CITATION_RE.search(chunk)):
      prefix = partial["prefix"] or ""
      if _CODEX_FILE_CITATION.startswith(prefix) and not any(
          m.end() > partial.start() for m in _FILE_REFERENCE_RE.finditer(chunk)):
        chunk = chunk[:partial.start()]
    return _FILE_REFERENCE_RE.sub(replace, chunk)

  return "\n".join(
    chunk if inside else normalize(chunk)
    for inside, chunk in _outside_fences(text))


def _panel_colour_from_tag(info: str) -> str:
  """The tint named anywhere in a tag's attributes, '' if none.

  A model that writes a tag also tends to reach for attributes
  (``<panel type="blue">``); the word is what carries the intent.
  """
  for word in re.findall(r"[a-z]+", info.lower()):
    if word in PANEL_TINTS:
      return word
  return ""


def _container_fence_opener(kind: str, info: str) -> str:
  info = _panel_colour_from_tag(info) if kind == "panel" else info.strip()
  logger.info("normalized a tag-formed %r container to a fence", kind)
  return f"```{kind}" + (f" {info}" if info else "")


def _inline_tag_segments(
  raw: str) -> list[tuple[str, str, str, str]] | None:
  """Split one line holding ``<panel …>…</panel>`` pairs into segments.

  Each segment is ``(kind, a, b, c)``. For prose, ``kind == "text"`` and
  ``c`` holds the text. For a pair, ``kind == "container"``, ``a`` is the
  container kind, ``b`` its tag attributes and ``c`` its body.
  ``None`` means "this line has no inline pair", so the caller keeps using
  the line-anchored open/close handling.

  A nested container tag or an empty body is refused: neither can be
  rewritten faithfully, and handing the author's line back verbatim is
  always better than emitting a broken fence.
  """
  matches = list(_INLINE_CONTAINER_TAG_RE.finditer(raw))
  if not matches:
    return None
  segments: list[tuple[str, str, str, str]] = []
  pos = 0
  for m in matches:
    kind = m.group(1).lower()
    info = (m.group(2) or "").strip()
    body = m.group(3).strip()
    if not body or re.search(r"</?(?:panel|fold)\b", body, re.IGNORECASE):
      return None
    if m.start() > pos:
      segments.append(("text", "", "", raw[pos:m.start()]))
    segments.append(("container", kind, info, body))
    pos = m.end()
  if pos < len(raw):
    segments.append(("text", "", "", raw[pos:]))
  return segments


def _rewrite_tag_blocks(chunk: str) -> str:
  """Rewrite tag-formed containers in one fence-free chunk.

  A stack keeps nesting correct: an inner ``</panel>`` closes the inner
  block, never the outer one. An unclosed block keeps all of the author's
  text but loses the tag markup (a raw ``<fold …>`` on the card is a leak,
  not a feature); any other malformed tag is left as the text the author
  wrote and logged once — a malformed tag must never silently swallow prose.
  """
  out: list[str] = []
  # (kind, info, original opener line, body lines)
  stack: list[tuple[str, str, str, list[str]]] = []

  def sink() -> list[str]:
    return stack[-1][3] if stack else out

  def keep_literal(lines: list[str]) -> None:
    logger.warning(
      "container tag left as literal text (unclosed or malformed): %r",
      lines[0].strip()[:80])
    sink().extend(lines)

  for raw in chunk.split("\n"):
    inline = _inline_tag_segments(raw)
    if inline is not None:
      target = sink()
      for kind, container_kind, info, body in inline:
        if kind == "text":
          if body.strip():
            # The prose around the tag keeps its own line: a fence cannot
            # share a line with anything.
            target.append(body.strip())
          continue
        target.append(_container_fence_opener(container_kind, info))
        target.append(body)
        target.append("```")
      continue
    opened = _OPEN_CONTAINER_TAG_RE.match(raw)
    if opened:
      kind = opened.group(1).lower()
      rest = (opened.group(3) or "").strip()
      if re.search(r"</(?:panel|fold)\b", rest, re.IGNORECASE):
        # A pair the inline path refused (nested / empty) — leave it alone
        # instead of opening a frame that will never close.
        keep_literal([raw])
        continue
      stack.append((kind, opened.group(2) or "", raw,
                    [rest] if rest else []))
      continue
    closed = _CLOSE_CONTAINER_TAG_RE.match(raw)
    if closed:
      kind = closed.group(1).lower()
      rest = (closed.group(2) or "").strip()
      if not stack or stack[-1][0] != kind:
        keep_literal([raw])
        continue
      block_kind, info, opener, body = stack.pop()
      if not any(line.strip() for line in body):
        keep_literal([opener, *body, raw])
        continue
      target = sink()
      target.append(_container_fence_opener(block_kind, info))
      target.extend(body)
      target.append("```")
      if rest:
        # Prose that shared the closing tag's line follows the block.
        target.append(rest)
      continue
    sink().append(raw)

  # Unclosed frames: never swallow the author's text, but never leave the
  # literal tag either. The opener markup would render verbatim on the card
  # (2026-12-11, oc_9db72…: a `<fold 其余核对细节` with no closer showed the
  # raw tag), so drop the tag itself while keeping the visible text — a
  # fold's info IS its title, a panel's info is only a colour.
  while stack:
    kind, info, opener, body = stack.pop()
    sink().extend(_salvage_unclosed(kind, info, opener, body))
  return "\n".join(out)


def _salvage_unclosed(kind: str, info: str, opener: str,
                      body: list[str]) -> list[str]:
  """Render an unclosed container frame without leaking its tag markup.

  A fold's ``info`` is the title the reader was meant to see, so it stays; a
  panel's is a colour name and is dropped. Every body line is preserved —
  the point is to remove the tag, never to hide content.
  """
  logger.warning(
    "unclosed %s container tag rendered as plain text (tag removed): %r",
    kind, opener.strip()[:80])
  lines: list[str] = []
  if kind == "fold" and info.strip():
    lines.append(info.strip())
  lines.extend(body)
  return lines


def _normalize_html_containers(text: str) -> str:
  """Rewrite <panel>/<fold> tag blocks as the fenced form they stand for.

  This is input tolerance at our own parser boundary, not Lark syntax: the
  rewrite produces exactly the fence ``rich_elements`` already understands,
  so the card that reaches Lark is still a Card V2 ``interactive_container``
  with a declared tint. Every rewrite is logged at INFO, because a model
  repeatedly using the alias is prompt drift worth seeing, not something to
  be quietly absorbed. Code fences are exempt — there the author is showing
  the syntax on purpose.
  """
  parts: list[str] = []
  for inside, chunk in _outside_fences(text):
    parts.append(chunk if inside else _rewrite_tag_blocks(chunk))
  return "\n".join(parts)


def _field_is_numeric(values: list[JsonValue], field: str) -> bool | None:
  """Whether every present ``field`` value is a number; None if never seen."""
  seen = False
  for row in values:
    if not isinstance(row, dict):
      continue
    value = row.get(field)
    if value is None:
      continue
    if isinstance(value, bool) or not isinstance(value, (int, float)):
      return False
    seen = True
  return True if seen else None


def _normalize_bar_axes(spec: JsonObject) -> JsonObject:
  """Swap a bar chart's x/y fields when they are the wrong way round.

  VChart (and Lark's chart docs) require ``xField`` to be the category and
  ``yField`` the value for a vertical bar; a horizontal bar is the same
  spec transposed, so it needs ``xField`` = value and ``yField`` = category
  *plus* ``direction: horizontal``. A spec that sets direction but keeps
  the vertical field order renders both axes with NO bars (2026-12-09,
  oc_623b670a…: a \"chart didn't render, only the axes\" report). Fix it
  here — a silent empty chart is the worst outcome, and the user cannot
  tell it apart from a Lark bug.
  """
  if spec.get("type") != "bar":
    return spec
  data = spec.get("data")
  if not isinstance(data, dict):
    return spec
  values = data.get("values")
  if not isinstance(values, list) or not values:
    return spec
  x_field = spec.get("xField")
  y_field = spec.get("yField")
  if not isinstance(x_field, str) or not isinstance(y_field, str):
    return spec
  x_numeric = _field_is_numeric(values, x_field)
  y_numeric = _field_is_numeric(values, y_field)
  if x_numeric is None or y_numeric is None or x_numeric == y_numeric:
    return spec
  horizontal = str(spec.get("direction") or "").strip().lower() == "horizontal"
  misplaced = (
    (not x_numeric and y_numeric) if horizontal else (x_numeric and not y_numeric)
  )
  if not misplaced:
    return spec
  fixed = dict(spec)
  fixed["xField"] = y_field
  fixed["yField"] = x_field
  logger.warning(
    "chart bar had x/y fields swapped for direction=%s; fixed %r/%r -> %r/%r",
    "horizontal" if horizontal else "vertical", x_field, y_field,
    fixed["xField"], fixed["yField"])
  return fixed


# Non-cartesian VChart types read a named category/value pair instead of
# xField/yField. A model that reuses the cartesian pair gets an empty plot
# with a successful render (2026-12-09: "饼图没有渲染出来" with no log line),
# so translate the aliases when the canonical names are absent.
_CHART_CATEGORY_VALUE_FIELDS: dict[str, tuple[str, str]] = {
  "pie": ("categoryField", "valueField"),
  "funnel": ("categoryField", "valueField"),
  "radar": ("categoryField", "valueField"),
  "linearProgress": ("categoryField", "valueField"),
  "circularProgress": ("categoryField", "valueField"),
  "wordCloud": ("nameField", "valueField"),
}


def _normalize_chart_fields(spec: JsonObject) -> JsonObject:
  """Map xField/yField to the field names a chart type actually reads.

  Only line / area / bar / scatter consume xField/yField; pie, funnel,
  radar, the progress charts and wordCloud each read a named
  category/value pair. Lark accepts the wrong spec with code=0 and draws an
  empty plot, so a silent miss is indistinguishable from a render bug.
  Canonical names win when both are present.
  """
  names = _CHART_CATEGORY_VALUE_FIELDS.get(str(spec.get("type")))
  if names is None:
    return spec
  category_name, value_name = names
  x_field = spec.get("xField")
  y_field = spec.get("yField")
  fixed = dict(spec)
  changed = False
  if category_name not in fixed and isinstance(x_field, str):
    fixed[category_name] = x_field
    changed = True
  if value_name not in fixed and isinstance(y_field, str):
    fixed[value_name] = y_field
    changed = True
  if not changed:
    return spec
  logger.warning(
    "chart %s used xField/yField; mapped to %s=%r %s=%r",
    spec.get("type"), category_name, fixed[category_name],
    value_name, fixed[value_name])
  return fixed


def _normalize_chart_title(spec: JsonObject) -> JsonObject:
  """Rewrite a bare-string chart title to the object form VChart requires.

  A VChart spec's ``title`` is an object (``{"text": "..."}``); a plain
  string is not a valid spec. This does NOT fail loudly anywhere: Lark
  accepts the card with code=0, the chart component fails to load, and the
  whole card body renders EMPTY — the answer is simply gone (2026-12-10,
  oc_623b670a…: two consecutive market-share answers arrived as blank
  cards; a live A/B on a temp chat proved string title → empty body while
  object title → renders). Translate the string so the model's intent
  survives; a blank string carries no title, so drop it.
  """
  title = spec.get("title")
  if not isinstance(title, str):
    return spec
  fixed = dict(spec)
  if not title.strip():
    del fixed["title"]
    logger.warning("chart title was blank; dropped")
    return fixed
  fixed["title"] = {"text": title}
  logger.warning(
    "chart title was a bare string; rewrote to %r", fixed["title"])
  return fixed


def _normalize_chart_color(spec: JsonObject) -> JsonObject:
  """A single color is a one-entry palette in a CardKit chart spec."""
  color = spec.get("color")
  if not isinstance(color, str):
    return spec
  fixed = dict(spec)
  if color.strip():
    fixed["color"] = [color.strip()]
  else:
    del fixed["color"]
  return fixed


# VChart's default outer radius behaves like ~0.6 of an explicit 1.0 (a pie
# with no outerRadius measured 197px across where outerRadius:1.0 measured
# 329px, identically on VChart 1.6.9 / 1.8.3 / 1.10.1 / 1.12.3 — the
# versions Lark bundles per client). A lone innerRadius >= ~0.6 therefore
# makes the hole at least as large as the pie: a zero-thickness ring that
# renders as NOTHING, with no error anywhere (2026-12-10, oc_623b670a…: the
# model followed this hint's own "0.6 wide ring" example and shipped
# innerRadius:0.6 alone). Lark's documented doughnut example pairs the radii
# (outerRadius 0.9 + innerRadius 0.3), so the renderer enforces that pair.
_PIE_DEFAULT_OUTER_RADIUS = 0.9


def _normalize_pie_radii(spec: JsonObject) -> JsonObject:
  """Pair a pie's innerRadius with an explicit outerRadius, VChart-style.

  Percentage strings ("60%") become decimals: VChart multiplies the layout
  radius by the raw spec value, and string * number is NaN geometry — it
  fails silently like every other radius mistake. An innerRadius at or above
  the outer radius is clamped below it (the same degenerate-ring failure).
  """
  if spec.get("type") != "pie":
    return spec
  inner = spec.get("innerRadius")
  if not inner:  # absent or 0 — a solid pie is already correct
    return spec
  fixed = dict(spec)
  if isinstance(inner, str):
    try:
      value = float(inner.strip().rstrip("%"))
    except ValueError:
      logger.warning("pie innerRadius %r is not numeric; dropped", inner)
      del fixed["innerRadius"]
      return fixed
    if value > 1:  # "60" and "60%" both mean 60 percent
      value /= 100
    fixed["innerRadius"] = value
    logger.warning("pie innerRadius was %r; rewrote to decimal %r",
                   inner, value)
    if value <= 0:
      del fixed["innerRadius"]
      return fixed
  else:
    value = inner
  outer = fixed.get("outerRadius")
  if outer is None:
    fixed["outerRadius"] = _PIE_DEFAULT_OUTER_RADIUS
    logger.warning(
      "pie innerRadius=%r without outerRadius; injected %r (a lone "
      "innerRadius is degenerate: VChart's default outer is ~0.6 and the "
      "hole swallows the pie)", value, _PIE_DEFAULT_OUTER_RADIUS)
    outer = _PIE_DEFAULT_OUTER_RADIUS
  if not isinstance(outer, (int, float)) or outer <= 0:
    logger.warning("pie outerRadius %r is not a positive number; "
                   "replaced with %r", outer, _PIE_DEFAULT_OUTER_RADIUS)
    fixed["outerRadius"] = _PIE_DEFAULT_OUTER_RADIUS
    outer = _PIE_DEFAULT_OUTER_RADIUS
  if value >= fixed["outerRadius"]:
    fixed["innerRadius"] = round(fixed["outerRadius"] * 0.7, 2)
    logger.warning("pie innerRadius %r >= outerRadius %r; clamped to %r",
                   value, fixed["outerRadius"], fixed["innerRadius"])
  return fixed


def _chart_element(payload: str) -> JsonObject | None:
  """Build a Card V2 `chart` element from a ```chart payload, or None.

  Accepts either a bare VChart spec or a wrapper ``{"chart_spec": {...},
  "aspect_ratio": "4:3"}``. None means "not renderable" — the caller falls
  back to a code block so the content is never silently lost.
  """
  size = len(payload.encode("utf-8"))
  if size > MAX_CHART_SPEC_BYTES:
    logger.warning(
      "chart block not rendered: spec is %d bytes (max %d)",
      size, MAX_CHART_SPEC_BYTES)
    return None
  try:
    parsed = json.loads(payload)
  except json.JSONDecodeError as exc:
    logger.warning("chart block not rendered: invalid JSON (%s)", exc)
    return None
  if not isinstance(parsed, dict):
    logger.warning(
      "chart block not rendered: expected a JSON object, got %s",
      type(parsed).__name__)
    return None

  element: JsonObject = {
    "tag": "chart",
    "aspect_ratio": "16:9",
    "color_theme": "brand",
    "height": "auto",
    "preview": True,
  }
  wrapped = parsed.get("chart_spec")
  if isinstance(wrapped, dict):
    for key in ("aspect_ratio", "height", "color_theme"):
      value = parsed.get(key)
      if isinstance(value, str):
        element[key] = value
    spec: object = wrapped
  else:
    spec = parsed
  if not isinstance(spec, dict):
    logger.warning("chart block not rendered: chart_spec is not an object")
    return None

  chart_type = spec.get("type")
  if chart_type not in CHART_TYPES:
    logger.warning(
      "chart block not rendered: unsupported chart type %r", chart_type)
    return None
  if "data" not in spec:
    logger.warning("chart block not rendered: spec has no 'data'")
    return None

  spec = _normalize_pie_radii(
    _normalize_chart_title(
      _normalize_chart_fields(_normalize_bar_axes(spec))))
  element["chart_spec"] = _normalize_chart_color(spec)
  return element


def _balance_font_tags(text: str) -> str:
  """Close a <font> left open at a paragraph break.

  Lark renders the two halves of a font tag that spans a blank line as
  separate blocks, then leaks the closing tag as literal ``</font>`` text
  (see AGENTS.md). Closing at the paragraph boundary is always better than
  the leak. Fenced code is untouched.
  """
  out: list[str] = []
  depth = 0
  in_code = False
  for line in text.split("\n"):
    stripped = line.strip()
    if stripped.startswith("```"):
      in_code = not in_code
    if not in_code:
      for match in _FONT_TAG_RE.finditer(line):
        tag = match.group(0)
        depth += 1 if tag[:5].lower() == "<font" else -1
        depth = max(depth, 0)
    if depth and not in_code and not stripped:
      if out:
        out[-1] += "</font>" * depth
      depth = 0
    out.append(line)
  if depth and out:
    out[-1] += "</font>" * depth
  return "\n".join(out)


def _is_table_line(line: str) -> bool:
  return line.lstrip().startswith("|")


_DELIMITER_CELL = re.compile(r"^\s*:?-{3,}:?\s*$")


def _table_cells(line: str) -> list[str]:
  """Split a pipe row into cells, dropping the outer empty cells of the fence.

  GFM escapes a pipe only after an ODD number of backslashes: ``\\|`` is an
  escaped backslash followed by a real separator, so a naive "preceded by a
  backslash" test overcounts cells and can turn a valid table invalid.
  """
  cells: list[str] = []
  current: list[str] = []
  backslashes = 0
  for char in line.strip():
    if char == "|" and backslashes % 2 == 0:
      cells.append("".join(current))
      current = []
      backslashes = 0
      continue
    current.append(char)
    backslashes = backslashes + 1 if char == "\\" else 0
  cells.append("".join(current))
  if cells and not cells[0].strip():
    cells = cells[1:]
  if cells and not cells[-1].strip():
    cells = cells[:-1]
  return cells


def _normalize_table_delimiters(content: str) -> str:
  """Make each table's delimiter row match its header's cell count.

  GFM (and Lark's Card V2 renderer) only recognises a table when the
  ``| --- | --- |`` row has exactly as many cells as the header above it. A
  model that writes one cell too many — ``| 文件 | 内容 |`` over
  ``| --- | --- | |`` — gets a silent literal paragraph, not a table
  (2026-12-11, oc_9db72…: "The table in this card is not rendered
  correctly"). The fix is deterministic, so do it here rather than hope the
  model never miscounts. Fenced code is left alone.
  """
  lines = content.split("\n")
  in_code = False
  for index, line in enumerate(lines):
    fence = line.strip()
    # ``` is the syntax nemo emits; ~~~ is valid CommonMark too, and a table
    # shown inside either must stay exactly as the author wrote it.
    if fence.startswith("```") or fence.startswith("~~~"):
      in_code = not in_code
      continue
    if in_code or not line.strip().startswith("|"):
      continue
    cells = _table_cells(line)
    # An empty cell is exactly the malformed surplus a model writes; the
    # non-empty cells must all be alignment tokens for this to be a delimiter.
    alignments = [cell for cell in cells if cell.strip()]
    if not alignments or not all(
        _DELIMITER_CELL.match(cell) for cell in alignments):
      continue
    if index == 0:
      continue
    header = lines[index - 1]
    if not header.strip().startswith("|"):
      continue
    width = len(_table_cells(header))
    if width == 0 or width == len(cells):
      continue
    fixed = cells[:width]
    fixed.extend(["---"] * (width - len(fixed)))
    lines[index] = "| " + " | ".join(cell.strip() for cell in fixed) + " |"
    logger.warning(
      "table delimiter row had %d cells under a %d-cell header; normalised",
      len(cells), width)
  return "\n".join(lines)


def _split_overflow_tables(content: str) -> list[str]:
  """Split markdown so no single component holds more than four tables.

  Lark renders at most 4 tables per markdown component and does not say what
  happens to a fifth, so the fifth starts a new component instead of being
  risked. Text stays with the table it followed; fenced code is never split.
  """
  chunks: list[str] = []
  cur: list[str] = []
  tables = 0
  in_table = False
  in_code = False

  for line in content.split("\n"):
    if line.strip().startswith("```"):
      in_code = not in_code
    table = not in_code and _is_table_line(line)
    if table and not in_table:
      if tables >= MAX_TABLES_PER_MARKDOWN:
        chunks.append("\n".join(cur).strip("\n"))
        cur = []
        tables = 0
      tables += 1
    in_table = table
    cur.append(line)
  chunks.append("\n".join(cur).strip("\n"))
  return [chunk for chunk in chunks if chunk.strip()]


def _container_children(payload: str, depth: int) -> list[JsonObject]:
  """Render a container's body; nested containers stop at the depth cap."""
  if depth >= _MAX_RICH_DEPTH:
    content = _balance_font_tags(_normalize_card_markdown(payload)).strip("\n")
    return [{"tag": "markdown", "content": content}] if content.strip() else []
  return rich_elements(payload, depth=depth + 1)


def _panel_element(info: str, payload: str, depth: int) -> JsonObject:
  """```panel <colour> — an interactive_container: a tinted block of text."""
  color = info.strip().lower()
  if color and color not in PANEL_TINTS:
    logger.warning(
      "panel block: unknown colour %r, using default", info.strip())
    color = ""
  return {
    "tag": "interactive_container",
    "width": "fill",
    "background_style": f"nemo_bg_{color}" if color else "default",
    "has_border": False,
    "corner_radius": "6px",
    "padding": "8px 12px",
    "behaviors": [],
    "elements": _container_children(payload, depth),
  }


def _used_panel_tints(node: JsonValue) -> list[str]:
  """The panel tints a card actually references, in first-seen order."""
  found: list[str] = []

  def walk(item: JsonValue) -> None:
    if isinstance(item, list):
      for child in item:
        walk(child)
      return
    if not isinstance(item, dict):
      return
    background = item.get("background_style")
    if (isinstance(background, str) and background in _PANEL_STYLE_NAMES
        and background not in found):
      found.append(background)
    for value in item.values():
      walk(value)

  walk(node)
  return found


def _card_config(elements: list[JsonObject]) -> JsonObject:
  """Card config, declaring only the panel tints this card uses.

  ``config.style.color`` is the documented way to define a colour usable by
  components; declaring the tints here (light + dark) is what keeps the
  panel readable in both themes.
  """
  config: JsonObject = {"update_multi": True}
  used = _used_panel_tints(elements)
  if used:
    colors: JsonObject = {}
    for name in used:
      light, dark = PANEL_TINTS[name[len("nemo_bg_"):]]
      colors[name] = {"light_mode": light, "dark_mode": dark}
    config["style"] = {"color": colors}
  return config


def _fold_element(info: str, payload: str, depth: int) -> JsonObject:
  """```fold <title> — a collapsible_panel with a plain_text header.

  Card V2 requires a collapsible_panel header title to be plain_text, so any
  markup the model put in the title is flattened rather than rejected.
  """
  title = "Details"
  raw = info.strip()
  if raw:
    # A plain_text header renders NO markup, so every inline tag is stripped
    # (its inner text stays) — a <text_tag> left in the title would read as
    # literal tag text on the card.
    title = _INLINE_TAG_STRIP_RE.sub("", raw)
    title = title.replace("**", "").replace("`", "").strip()
    title = title or "Details"
  return {
    "tag": "collapsible_panel",
    "expanded": False,
    "header": {
      "title": {"tag": "plain_text", "content": title[:100]},
      "vertical_align": "center",
    },
    "border": {"color": "grey", "corner_radius": "5px"},
    "elements": _container_children(payload, depth),
  }


def _normalize_card_markdown(text: str, *, streaming: bool = False) -> str:
  if streaming:
    text = preview_visualization(text)
  text = _normalize_markdown_images(text)
  text = _normalize_file_references(text, streaming=streaming)
  return _normalize_inline_html(text)


def rich_elements(text: str, *, depth: int = 0) -> list[JsonObject]:
  """Render a reply as card elements.

  ```chart fences become native charts, ```panel a tinted container and
  ```fold a collapsible section. Everything else stays markdown, so a reply
  with no rich block yields exactly what it did before.
  """
  elements: list[JsonObject] = []
  charts = 0
  for kind, info, payload in _split_rich_fences(
      _normalize_html_containers(text)):
    if kind == "markdown":
      payload = _normalize_card_markdown(payload)
      foreign = _foreign_html_tags(payload)
      if foreign:
        logger.warning(
          "reply contains HTML Lark renders verbatim: %s", ", ".join(foreign))
      if _styled_tags_in_code_spans(payload):
        logger.warning(
          "reply wraps an inline <font>/<text_tag> in backticks; Lark "
          "renders the tag as literal text there")
      content = _normalize_table_delimiters(
        _balance_font_tags(payload)).strip("\n")
      if content.strip():
        for piece in _split_overflow_tables(content):
          elements.append({"tag": "markdown", "content": piece})
      continue
    if kind == "panel":
      elements.append(_panel_element(info, payload, depth))
      continue
    if kind == "fold":
      elements.append(_fold_element(info, payload, depth))
      continue
    element: JsonObject | None = None
    if charts < MAX_CHARTS_PER_CARD:
      element = _chart_element(payload)
    else:
      logger.warning(
        "chart block not rendered: card already has %d charts",
        MAX_CHARTS_PER_CARD)
    if element is None:
      elements.append({
        "tag": "markdown",
        "content": f"```json\n{payload.strip()}\n```",
      })
    else:
      elements.append(element)
      charts += 1
  return elements


def card_with_media_as_text(card: JsonObject) -> JsonObject:
  """Render a rejected turn card with chart data and image captions inline."""
  def _rewrite(node: JsonValue) -> JsonValue:
    if isinstance(node, list):
      return [_rewrite(item) for item in node]
    if not isinstance(node, dict):
      return node
    tag = node.get("tag")
    spec = node.get("chart_spec")
    if tag == "chart" and isinstance(spec, dict):
      data = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
      return {"tag": "markdown", "content": f"```json\n{data}\n```"}
    content = node.get("content")
    if tag in ("markdown", "lark_md") and isinstance(content, str):
      return {**node, "content": _normalize_markdown_images(content, as_text=True)}
    return {key: _rewrite(value) for key, value in node.items()}

  return {**card, "body": _rewrite(card.get("body", {}))}


def _tool_type_and_detail(summary: str) -> tuple[str, str]:
  """Split a tool summary 'Type: detail' into (type, detail)."""
  if ":" in summary:
    t, d = summary.split(":", 1)
    return t.strip(), d.strip()
  return summary.strip(), ""


MAX_TOOLS_PER_GROUP = 5


def _split_into_groups(steps: list[ThinkingStep]) -> list[tuple[str, list[ThinkingStep]]]:
  """Split steps into groups. Each group = (text or '', [tool/thinking steps]).

  A new group starts at each answer step. Tool/thinking/reasoning steps
  attach to the current group. If the first step isn't an answer, the
  first group has empty text.
  """
  groups: list[tuple[str, list[ThinkingStep]]] = []
  cur_text: str = ""
  cur_steps: list[ThinkingStep] = []
  started = False

  for s in steps:
    if s.kind == "answer":
      if started:
        groups.append((cur_text, cur_steps))
      cur_text = s.content
      cur_steps = []
      started = True
    else:
      if not started:
        started = True  # first group with no leading answer
      cur_steps.append(s)
  if started:
    groups.append((cur_text, cur_steps))
  return groups


def _render_tool_lines(tool_steps: list[ThinkingStep]) -> list[str]:
  """Coalesce consecutive same-type tool steps into rendered lines."""
  lines: list[str] = []
  pending_type: str = ""
  pending_details: list[str] = []

  def _flush() -> None:
    if not pending_type:
      return
    details = [d for d in pending_details if d]
    if details:
      joined = ", ".join(details)
      if len(joined) > 200:
        joined = joined[:197] + "..."
      lines.append(
        f"<font color='grey'>{pending_type}:</font> {_escape_md(joined)}")
    else:
      lines.append(
        f"<font color='grey'>{pending_type}</font> × {len(pending_details)}")

  for s in tool_steps:
    ttype, detail = _tool_type_and_detail(s.content)
    if ttype == pending_type:
      pending_details.append(detail)
    else:
      _flush()
      pending_type = ttype
      pending_details = [detail]
  _flush()
  return lines


def _timeline_entries(
  groups: list[tuple[str, list[ThinkingStep]]],
) -> list[tuple[str, str]]:
  """Build ordered ("text" | "tool" | "divider", content) timeline entries.

  Each group renders its text, then its thinking steps, then the last
  MAX_TOOLS_PER_GROUP tool calls (with a "+N earlier" indicator if dropped).
  Groups are separated by a horizontal rule.
  """
  entries: list[tuple[str, str]] = []
  for i, (text, grp_steps) in enumerate(groups):
    if i > 0:
      entries.append(("divider", "---"))

    if text:
      t = _sanitize_markdown(preview_visualization(text))
      if len(t) > 300:
        t = t[:297] + "..."
      entries.append(("text", _escape_md(t)))

    # Separate thinking/reasoning/compact and tool steps while preserving
    # order. Compact-boundary steps render in the same "text" lane as
    # thinking — they're brief informational lines, not tool calls.
    thinkings = [s for s in grp_steps if s.kind in ("thinking", "reasoning")]
    tools = [s for s in grp_steps if s.kind == "tool"]

    # Render thinking blocks (all of them — not counted toward tool limit)
    for th in thinkings:
      tx = _sanitize_markdown(th.content)
      if len(tx) > 200:
        tx = tx[:197] + "..."
      entries.append(("text", _escape_md(tx)))

    # Apply 5-tool limit: keep the last MAX_TOOLS_PER_GROUP
    dropped = max(0, len(tools) - MAX_TOOLS_PER_GROUP)
    kept_tools = tools[dropped:]
    if dropped > 0:
      entries.append((
        "tool",
        f"<font color='grey'>… +{dropped} earlier tool call"
        f"{'s' if dropped > 1 else ''}</font>",
      ))
    for line in _render_tool_lines(kept_tools):
      entries.append(("tool", line))
  return entries


def _trim_entries_to_budget(
  entries: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], int]:
  """Drop oldest entries until under TIMELINE_CHAR_BUDGET.

  Returns (kept_entries, omitted_count). A done card's whole timeline is a
  single uncapped group, so the per-group tool cap alone can't bound it —
  this byte budget is the backstop that guarantees the panel fits.
  """
  def _sz(e: tuple[str, str]) -> int:
    return len(e[1]) + 8  # + small per-element JSON overhead estimate

  total = sum(_sz(e) for e in entries)
  omitted = 0
  while entries and total > TIMELINE_CHAR_BUDGET:
    e = entries.pop(0)
    total -= _sz(e)
    if e[0] != "divider":
      omitted += 1
  # Trimming can leave a now-leading divider — drop it.
  while entries and entries[0][0] == "divider":
    entries.pop(0)
  return entries, omitted


def timeline_overflows(steps: list[ThinkingStep]) -> bool:
  """True if the timeline would be trimmed to fit (i.e. detail was dropped).

  The done-card path uses this to decide whether to attach the full,
  uncapped timeline as a .md file.
  """
  entries = _timeline_entries(_split_into_groups(steps))
  _, omitted = _trim_entries_to_budget(entries)
  return omitted > 0


def _collapsible_thinking(
  steps: list[ThinkingStep], *, expanded: bool = False, title: str = "",
) -> JsonObject:
  """Build a collapsible_panel with grouped narrative text + tool lines.

  Steps are split into groups at each text step. Each group shows:
  - The group's text (default font)
  - Any thinking steps (default font)
  - The last MAX_TOOLS_PER_GROUP tool calls (small font, grey type)
  - A "+N earlier" indicator if tools were dropped

  The whole timeline is then trimmed to TIMELINE_CHAR_BUDGET (oldest entries
  first) so it can never exceed Lark's card size limit. Header shows the
  number of groups, not the total step count. Groups are separated by an hr.
  """
  groups = _split_into_groups(steps)
  total_groups = len(groups)
  entries = _timeline_entries(groups)

  entries, omitted = _trim_entries_to_budget(entries)
  if omitted:
    entries.insert(0, (
      "text",
      f"<font color='grey'>… {omitted} earlier timeline "
      f"entr{'ies' if omitted != 1 else 'y'} omitted</font>",
    ))

  # Coalesce consecutive entries of the same kind into markdown blocks.
  elements: list[JsonObject] = []
  buf: list[str] = []
  buf_kind: str = ""

  def _emit() -> None:
    if not buf:
      return
    content = "  \n".join(buf)
    el: JsonObject = {"tag": "markdown", "content": content}
    if buf_kind == "tool":
      el["text_size"] = "notation"
    elements.append(el)

  for kind, content in entries:
    if kind == "divider":
      _emit()
      buf = []
      buf_kind = ""
      elements.append({"tag": "hr"})
      continue
    if kind != buf_kind:
      _emit()
      buf = []
      buf_kind = kind
    buf.append(content)
  _emit()

  if not elements:
    elements = [{"tag": "markdown", "content": "_none_"}]

  return {
    "tag": "collapsible_panel",
    "expanded": expanded,
    "header": timeline_header(title or f"Thinking ({total_groups})"),
    "vertical_spacing": "4px",
    "elements": elements,
  }


def card_exceeds_rollover(card: JsonObject, limit: int) -> bool:
  """True when ``card`` is too big to keep PATCHing and must roll over.

  Shared by the Working card and a live Monitor's card so both roll at the
  same size: freeze the current card, continue on a new one.
  """
  if _count_elements(card.get("body", {})) > MAX_CARD_ELEMENTS:
    return True
  return card_content_bytes(card) > limit


def card_content_bytes(card: JsonObject) -> int:
  """Serialized size of a card's `content`, as Lark measures it (utf-8)."""
  return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def is_card_oversized(card: JsonObject) -> bool:
  """True if the card exceeds a Lark render limit.

  Lark accepts an oversized card with code=0 but renders an empty body, so
  callers must check this before PATCHing instead of relying on an exception.
  Two limits apply: the content byte cap and the 200-element cap.
  """
  if card_content_bytes(card) > LARK_CARD_BYTE_LIMIT:
    return True
  return _count_elements(card.get("body", {})) > MAX_CARD_ELEMENTS


def _count_elements(node: JsonValue) -> int:
  """Count every component, including those nested in containers/columns.

  Text primitives (``plain_text`` / ``lark_md``) are content, not components,
  so they are not counted — a title alone must not tip a card over the cap.
  """
  if isinstance(node, list):
    return sum(_count_elements(item) for item in node)
  if not isinstance(node, dict):
    return 0
  tag = node.get("tag")
  total = 1 if isinstance(tag, str) and tag not in _TEXT_TAGS else 0
  return total + sum(_count_elements(value) for value in node.values())


def render_timeline_markdown(steps: list[ThinkingStep]) -> str:
  """Render the FULL (uncapped) thinking timeline as plain markdown.

  Used to attach a long turn's complete timeline as a .md file when the
  inline card panel is capped to MAX_THINKING_GROUPS.
  """
  groups = _split_into_groups(steps)
  out: list[str] = []
  for i, (text, grp_steps) in enumerate(groups):
    out.append(f"## Step group {i + 1}/{len(groups)}")
    if text:
      out.append(preview_visualization(text))
    for s in grp_steps:
      if s.kind in ("thinking", "reasoning"):
        out.append(f"> {s.content}")
      elif s.kind == "tool":
        out.append(f"- {s.content}")
    out.append("")
  return "\n".join(out).rstrip() + "\n"


def _note_element(text: str) -> JsonObject:
  """Small footer text. Uses markdown instead of deprecated 'note' tag (V2)."""
  return {
    "tag": "markdown",
    "content": f"<font color='grey'>{text}</font>",
    "text_size": "notation",
  }


MEETING_VOICE_ACTION = "meeting_voice:"


@dataclass(frozen=True)
class MeetingControls:
  token: str
  recording_only: bool = False
  revision: int = 0


def _stop_button(
  chat_id: str = "", action: str = "__stop__", *, meeting: MeetingControls | None = None,
) -> JsonObject:
  """Render the active turn controls, scoped to a fork or voice session when present."""
  if meeting is None:
    return _buttons_row([("Stop", action, "danger")], chat_id)
  prefix = f"{MEETING_VOICE_ACTION}{meeting.token}:"
  audio_action = "unmute" if meeting.recording_only else "mute"
  return _buttons_row([
    ("Leave", prefix + "leave", "danger"),
    (audio_action.capitalize(), f"{prefix}{audio_action}:{meeting.revision}", "default"),
  ], chat_id)


def _shell_abort_button(job_id: str, chat_id: str = "") -> JsonObject:
  """Build an Abort button for an operator-started shell job."""
  return {
    "tag": "column_set",
    "flex_mode": "none",
    "background_style": "default",
    "columns": [{
      "tag": "column",
      "width": "auto",
      "vertical_align": "top",
      "elements": [{
        "tag": "button",
        "text": {"tag": "plain_text", "content": "Abort"},
        "type": "danger",
        "value": {
          "action": "shell_abort",
          "job_id": job_id,
          "chat_id": chat_id,
        },
      }],
    }],
  }


def _format_answer_text(answer: object) -> str:
  """Format an AskUserQuestion answer for inline display."""
  if isinstance(answer, list):
    if not answer:
      return "_(none)_"
    return ", ".join(_escape_md(str(a)) for a in answer)
  text = str(answer or "")
  if not text:
    return "_(no answer)_"
  return _escape_md(text)


def _answered_questions_element(
  answered: list["AnsweredQuestion"],
) -> JsonObject:
  """Render previously-answered AskUserQuestion entries as a single
  markdown block: one ``❓ <header> → ✅ <answer>`` line per entry."""
  lines: list[str] = []
  for aq in answered:
    header = _escape_md(aq.header or aq.question or "Question")
    lines.append(f"❓ **{header}** → ✅ {_format_answer_text(aq.answer)}")
  return {"tag": "markdown", "content": "\n".join(lines)}


def _display_width(text: str) -> int:
  """Width of ``text`` in display columns (CJK / fullwidth = 2)."""
  return sum(
    2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


# Lark renders a button caption on ONE line and silently clips what does not
# fit. AskUserQuestion labels are often a whole clause ("柱身蓝太亮，想要更深"),
# so with two buttons per row the tail was cut off and unreadable (2026-11-15).
# Captions are therefore clipped to this many display columns; the FULL label
# and its explanation live in the card body, keyed by the same A/B/C marker.
_ASKQ_BUTTON_LABEL_COLUMNS = 12


def clip_display(text: str, columns: int) -> str:
  """Clip ``text`` to at most ``columns`` display columns, ``…``-terminated.

  Public because the rule is a cross-module contract: every card builder that
  puts text on a BUTTON owns the same one-line-clip constraint, and each must
  clip the same way or the same string renders differently on two cards.
  """
  if _display_width(text) <= columns:
    return text
  out: list[str] = []
  used = 0
  for ch in text:
    w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    if used + w > max(1, columns - 1):
      break
    out.append(ch)
    used += w
  return "".join(out) + "…"


def _askq_marker(oidx: int) -> str:
  """Option marker: A, B, C … (falls back to a number past ``Z``)."""
  if 0 <= oidx < 26:
    return chr(ord("A") + oidx)
  return str(oidx + 1)


def _pending_question_elements(
  pending: "PendingQuestion",
  chat_id: str,
  hint: str = "Tap an option, or type your answer in chat.",
) -> list[JsonObject]:
  """Render an in-flight AskUserQuestion as inline card elements.

  Each question renders as: header + question text, then the options as
  BODY text (``**A.** label — description``) so the explanation of every
  option is readable without opening the Thinking panel, then one row of
  SHORT buttons (``A · label`` clipped to fit) plus an "Other" fallback,
  and a Submit button for multi-select. Selected options get a leading
  ``✓`` and a primary button colour so the user can see their picks
  before the loop completes.

  Action strings match ``askq:{nonce}:{qidx}:{oidx}`` (or ``:other`` /
  ``:done``) so ``nemo.permissions._parse_askq_action`` parses them.
  """
  elements: list[JsonObject] = []
  questions = pending.questions or []
  answers = pending.answers or {}
  nonce = pending.nonce

  for qidx, question in enumerate(questions):
    if not isinstance(question, dict):
      continue
    if qidx > 0:
      elements.append({"tag": "hr"})

    header = str(question.get("header") or question.get("question") or "Question")
    q_text = str(question.get("question", ""))
    multi_select = bool(question.get("multiSelect", False))
    options = question.get("options", []) or []

    elements.append({
      "tag": "markdown",
      "content": f"❓ **{_escape_md(header)}**",
    })
    if q_text and q_text != header:
      elements.append({"tag": "markdown", "content": _escape_md(q_text)})

    selected = answers.get(qidx)
    selected_set: set[str] = set()
    if isinstance(selected, list):
      selected_set = {str(x) for x in selected}
    elif isinstance(selected, str) and selected:
      selected_set = {selected}

    # Collect option labels so we know which selected values are
    # free-text "Other" answers (typed by the user, not in the option
    # list) and need an explicit visual confirmation line — otherwise
    # the click + typed-answer flow has no visible feedback on the card
    # and looks like the bot silently ignored the reply.
    option_labels: set[str] = set()
    option_lines: list[str] = []
    button_rows: list[tuple[str, str, str]] = []
    for oidx, opt in enumerate(options):
      if not isinstance(opt, dict):
        continue
      label = str(opt.get("label") or opt.get("description") or f"Option {oidx + 1}")
      option_labels.add(label)
      marker = _askq_marker(oidx)

      # The body carries the full label AND the option's explanation. The
      # model's own lead-in text lands in the collapsed Thinking panel, so
      # without this the user had to ask what the options meant.
      desc = " ".join(str(opt.get("description") or "").split())
      line = f"**{marker}.** {_escape_md(label)}"
      if desc and desc != label:
        line += f" — {_escape_md(desc)}"
      option_lines.append(line)

      check = "✓ " if label in selected_set else ""
      btn_type = "primary" if label in selected_set else "default"
      button_rows.append((
        f"{check}{marker} · {clip_display(label, _ASKQ_BUTTON_LABEL_COLUMNS)}",
        f"askq:{nonce}:{qidx}:{oidx}",
        btn_type,
      ))

    if option_lines:
      elements.append({
        "tag": "markdown",
        "content": "\n".join(option_lines),
      })

    button_rows.append((
      "Other (type)",
      f"askq:{nonce}:{qidx}:other",
      "default",
    ))

    for start in range(0, len(button_rows), 2):
      elements.append(_buttons_row(button_rows[start:start + 2], chat_id))

    # Render any typed "Other" answer that is not in the option list so
    # the user gets immediate confirmation that their reply was received.
    free_text_answers = sorted(selected_set - option_labels)
    if free_text_answers:
      shown = ", ".join(_escape_md(a) for a in free_text_answers)
      elements.append({
        "tag": "markdown",
        "content": f"<font color='green'>✓ Your answer: {shown}</font>",
      })

    if multi_select:
      done_label = "Submit ✓" if selected_set else "Submit"
      elements.append(_buttons_row(
        [(done_label, f"askq:{nonce}:{qidx}:done", "primary")],
        chat_id,
      ))

  if hint and questions and any(isinstance(q, dict) for q in questions):
    elements.append(_note_element(hint))

  return elements


def _working_elements(
  *,
  steps: list[ThinkingStep],
  current_tool: str = "",
  include_stop_button: bool,
  chat_id: str = "",
  stop_action: str = "__stop__",
  status_notice: str = "",
  rate_limit_notice: str = "",
  compact_notice: str = "",
  answered_questions: list["AnsweredQuestion"] | None = None,
  pending_question: "PendingQuestion | None" = None,
  thinking_expanded: bool = False,
) -> list[JsonObject]:
  """Build the shared body for working/stopping/stopped phases."""
  elements: list[JsonObject] = []
  if status_notice:
    # Live "what's happening right now" hint, shown above the timeline so
    # an otherwise-silent stretch (e.g. a recall turn reading a transcript
    # before first-token) doesn't look like the daemon has stalled. Blue
    # reads as in-progress info, distinct from rate-limit's orange warning.
    # Callers clear it once real progress streams.
    elements.append({
      "tag": "markdown",
      "content": f"<font color='blue'>{status_notice}</font>",
    })
  if rate_limit_notice:
    elements.append({
      "tag": "markdown",
      "content": f"<font color='orange'>{rate_limit_notice}</font>",
    })
  # Answered questions sit just below status banners and above the
  # current-tool / thinking sections so the user keeps seeing what they
  # picked for the rest of the turn.
  if answered_questions:
    elements.append(_answered_questions_element(answered_questions))
  if pending_question is not None and pending_question.questions:
    elements.extend(_pending_question_elements(pending_question, chat_id))
  if current_tool:
    elements.append({"tag": "markdown", "content": f"`{current_tool}`"})
  if steps:
    elements.append(_collapsible_thinking(steps, expanded=thinking_expanded))
  if compact_notice:
    # After the Thinking panel: the compaction info text sits below
    # thinking. Grey reads as informational status.
    elements.append({
      "tag": "markdown",
      "content": f"<font color='grey'>{compact_notice}</font>",
    })
  if include_stop_button:
    elements.append(_stop_button(chat_id, stop_action))
  return elements


# ---------------------------------------------------------------------------
# CardKit entity working card (CARDKIT_PLAN.md Stage A)
# ---------------------------------------------------------------------------
#
# CardKit can patch the timeline title, preview, tool status and compaction
# notice by element ID and append new timeline steps. Structural changes
# such as answered or pending questions use a whole-card PUT.
#
# The payload shapes this depends on were verified live 2026-12-11
# (spike3): empty collapsible_panel at create, " " as a blank markdown
# element, hr mixed into an append, and patching the blank status.

STATUS_ELEMENT_ID = "status"
TIMELINE_ELEMENT_ID = "timeline"
#: The grey context-compaction status line. Its own element AFTER the
#: Thinking panel (the user asked for the compaction info text to sit below
#: thinking), addressable so a mid-turn compact notice change is one content
#: PATCH and never a whole PUT that would collapse the open panel.
COMPACT_ELEMENT_ID = "compact"
#: The answer body. Empty (" " blank placeholder) while working; Stage B
#: streams the final text into it. A whole PUT (Done) replaces the card, so
#: the element only lives on the working-phase render.
ANSWER_ELEMENT_ID = "answer"


def entity_step_id(index: int) -> str:
  """Stable element id of timeline step ``index`` (positional, append-only)."""
  return f"step_{index}"


def entity_status_content(
  *,
  status_notice: str = "",
  rate_limit_notice: str = "",
  current_tool: str = "",
) -> str:
  """The consolidated status block: banners + current tool in one element.

  The legacy working card renders each of these as its own markdown
  element; the entity card consolidates them because the element's content
  is the unit of patch — N banners would cost N ops per refresh, this
  costs one. Lines join with "  \\n" (Lark markdown hard break) in the
  legacy order: blue status, orange rate-limit, then the backticked current
  tool.

  The grey context-compaction notice is deliberately NOT here — it has its
  own element AFTER the Thinking panel (``entity_compact_content`` /
  ``COMPACT_ELEMENT_ID``), so the info text sits below thinking.

  All empty → ``" "``: Lark rejects a markdown element with empty content,
  and a single space is the verified blank placeholder (spike3 S01 creates
  with it, S04 patches it into real content).
  """
  lines: list[str] = []
  if status_notice:
    lines.append(f"<font color='blue'>{status_notice}</font>")
  if rate_limit_notice:
    lines.append(f"<font color='orange'>{rate_limit_notice}</font>")
  if current_tool:
    lines.append(f"`{current_tool}`")
  if not lines:
    return " "
  return "  \n".join(lines)


def entity_compact_content(compact_notice: str = "") -> str:
  """The compaction status element: a grey one-liner, or the blank placeholder.

  Lives in its own element after the Thinking panel: the notice changes
  twice per compaction (started → finished summary), and an element PATCH
  is the only update that does not rebuild the card (a whole PUT resets
  the Thinking panel's client-local open state).
  """
  if not compact_notice:
    return " "
  return f"<font color='grey'>{compact_notice}</font>"


def entity_answer_content(answer: str = "") -> str:
  """Render the live preview or the blank placeholder required by Lark."""
  # The live reveal writes the model's text straight into a markdown
  # element, so apply the same inline formatting as the final card.
  return _normalize_card_markdown(answer, streaming=True) or " "


_TURN_SUMMARY_CHARS = 100
_SUMMARY_LINK_RE = re.compile(rf"!?\[([^\]\n]*)\]\((?:{_MARKDOWN_TARGET})\)")
_SUMMARY_LINE_PREFIX_RE = re.compile(r"^\s*(?:#{1,6}|>|[-+*]|\d+[.)])\s+", re.MULTILINE)


def turn_summary(text: str) -> str:
  """A short plain-text excerpt for the Lark conversation list."""
  chunks = _split_rich_fences(_normalize_html_containers(preview_visualization(text[:4096])))
  prose = "\n".join(
    chunk for kind, _, payload in chunks if kind != "chart"
    for fenced, chunk in _outside_fences(payload) if not fenced)
  prose = _normalize_file_references(prose, streaming=True)
  prose = _SUMMARY_LINK_RE.sub(r"\1", prose)
  prose = _SUMMARY_LINE_PREFIX_RE.sub("", prose)
  prose = _INLINE_TAG_STRIP_RE.sub("", prose)
  prose = prose.replace("**", "").replace("`", "")
  summary = " ".join(_sanitize_markdown_keep_newlines(prose).split())
  if len(summary) > _TURN_SUMMARY_CHARS:
    return summary[:_TURN_SUMMARY_CHARS - 1].rstrip() + "…"
  return summary


#: How much of the newest thinking text the preview line carries. One
#: glanceable line on a phone; the timeline holds the full text.
THINKING_PREVIEW_CHARS = 160

#: Characters the preview drops outright. Backticks: the tail cut can
#: separate a pair, and ONE surviving backtick opens an inline-code span
#: that swallows the rest of the answer line. A named constant so a
#: permanent control can switch the strip off.
_PREVIEW_DROP_CHARS = "`"


def thinking_preview(summary: str, limit: int = THINKING_PREVIEW_CHARS) -> str:
  """One grey line previewing the newest thinking.

  While the model reasons there are no answer deltas, so the live answer
  element used to sit on an old narration (or stay blank) even though the
  Thinking panel kept growing. This puts the TAIL of the newest thinking
  block there instead — the end of a thought is what the model is currently
  on — flattened to one line, escaped (thinking is plain text, not the
  user's markdown) and wrapped in a grey ``<font>`` so it never reads as
  the answer itself.

  Returns "" for blank input (the caller then leaves the line alone). The
  caller overwrites the preview with the answer text as soon as deltas
  arrive, so this is only ever the "no answer yet" state.
  """
  # Only the tail is ever shown, so flatten a bounded slice: a verbose
  # reasoning block can be tens of KB and sanitizing all of it per event just
  # to keep the last `limit` chars is wasted work.
  if len(summary) > limit * 4:
    summary = summary[-limit * 4:]
  text = " ".join(_sanitize_markdown(summary).split())
  if not text:
    return ""
  if len(text) > limit:
    text = "…" + text[-limit:]
  # Drop backticks: the cut can separate a pair, and ONE surviving backtick
  # opens an inline-code span that swallows the rest of the answer line.
  # Iterate the string so the constant really is a set of characters.
  for ch in _PREVIEW_DROP_CHARS:
    text = text.replace(ch, "")
  return f"<font color='grey'>{_escape_md(text)}</font>"


def entity_step_element(index: int, step: ThinkingStep) -> JsonObject:
  """Render ONE timeline step as an append-only child of the timeline.

  Mirrors the legacy timeline's per-entry rendering — same truncation
  (200 thinking / 300 answer), same escaping, same grey tool line — so
  both transports show the same text. Deliberately NO cross-step
  coalescing, no 5-tool cap and no char-budget trim: children are
  appended once and never rewritten, and the Done card re-renders the
  full timeline canonically anyway.
  """
  element: JsonObject = {
    "tag": "markdown",
    "element_id": entity_step_id(index),
  }
  if step.kind == "tool":
    # _render_tool_lines([step]) yields exactly one line for one step
    # (empty content yields none — legacy drops such steps too; the " "
    # keeps the appended child valid instead of crashing or skipping the
    # positional id).
    lines = _render_tool_lines([step])
    element["content"] = lines[0] if lines else " "
    element["text_size"] = "notation"
  elif step.kind in ("thinking", "reasoning"):
    text = _sanitize_markdown(step.content)
    if len(text) > 200:
      text = text[:197] + "..."
    element["content"] = _escape_md(text)
  else:  # answer
    text = _sanitize_markdown(preview_visualization(step.content))
    if len(text) > 300:
      text = text[:297] + "..."
    element["content"] = _escape_md(text)
  return element


def entity_timeline_children(steps: list[ThinkingStep]) -> list[JsonObject]:
  """Every timeline child for ``steps``, in append order.

  One element per step (positional id). An answer step is preceded by an
  hr divider UNLESS it is the very first step: legacy separates GROUPS
  with hr and a new group starts at each answer, so the divider belongs
  before every answer that does not open the first group. The hr carries
  no element_id — dividers are decorative and never addressed again.
  """
  children: list[JsonObject] = []
  for i, step in enumerate(steps):
    if step.kind == "answer" and i > 0:
      children.append({"tag": "hr"})
    children.append(entity_step_element(i, step))
  return children


def build_entity_working_card(
  *,
  steps: list[ThinkingStep] | None = None,
  elapsed: int = 0,
  has_tool_calls: bool | None = None,
  current_tool: str = "",
  chat_id: str = "",
  stop_action: str = "__stop__",
  meeting: MeetingControls | None = None,
  status_notice: str = "",
  rate_limit_notice: str = "",
  compact_notice: str = "",
  answered_questions: list["AnsweredQuestion"] | None = None,
  pending_question: "PendingQuestion | None" = None,
  summary: str = "",
) -> JsonObject:
  """Build the working-phase card for the CardKit entity transport.

  Used both for the initial CREATE (``steps`` empty → empty timeline and
  blank status, both verified acceptable by Lark) and for whole-card PUTs
  when a structural change (answered/pending questions) forces a rebuild —
  a PUT carries the current steps as the panel's children, and the entity
  keeps their ids (Phase 0 Q2: PUT preserves element_id + sequence).

  The timeline comes first. Its header carries the elapsed clock so each
  tick can patch that element in place. The preview and tool status follow.
  """
  steps = steps or []
  answered_questions = answered_questions or []
  if has_tool_calls is None:
    has_tool_calls = any(step.kind == "tool" for step in steps)
  elements: list[JsonObject] = [{
    "tag": "collapsible_panel",
    "element_id": TIMELINE_ELEMENT_ID,
    "expanded": False,
    "header": timeline_header(turn_duration_title(
      elapsed, has_tool_calls=has_tool_calls)),
    "vertical_spacing": "4px",
    "elements": entity_timeline_children(steps),
  }, {
    "tag": "markdown",
    "element_id": ANSWER_ELEMENT_ID,
    "content": " ",
  }, {
    "tag": "markdown",
    "element_id": STATUS_ELEMENT_ID,
    "content": entity_status_content(
      status_notice=status_notice,
      rate_limit_notice=rate_limit_notice,
      current_tool=current_tool,
    ),
  }]
  if answered_questions:
    elements.append(_answered_questions_element(answered_questions))
  if pending_question is not None and pending_question.questions:
    elements.extend(_pending_question_elements(pending_question, chat_id))
  elements.append({
    # The grey compaction status line sits AFTER the Thinking panel (the
    # user asked for the info text below thinking). Its own addressable
    # element, not part of status: a started/finished notice change is a
    # content PATCH, never a whole PUT that collapses an open panel.
    "tag": "markdown",
    "element_id": COMPACT_ELEMENT_ID,
    "content": entity_compact_content(compact_notice),
  })
  elements.append(_stop_button(chat_id, stop_action, meeting=meeting))
  config = _card_config(elements)
  config["summary"] = {"content": summary or "Working…"}
  return {
    "schema": "2.0",
    # No header on purpose — see the docstring: a header can only change via
    # a whole PUT, and a PUT collapses the Thinking panel the user opened.
    "body": {"direction": "vertical", "elements": elements},
    "config": config,
  }


def build_stale_card(reason: str = "") -> JsonObject:
  """A one-line pointer card for a turn card that had to be abandoned.

  Written through the LEGACY message PATCH: a degraded entity accepts no
  further CardKit op, so without this its message sits in the chat showing
  the last "Working…" render for ever (2026-12-13: a rolled-over part
  degraded on a CardKit 300308 and stayed on screen above the real answer).
  Destroying the dead entity's element structure (G1) is the point here —
  the card is being replaced, not updated. ``reason`` is logged by the
  caller; it is deliberately not shown to the user.
  """
  del reason  # internal detail: the caller logs it
  return _markdown_card([
    "<font color='grey'>⚠️ 这张卡片已失效，最终结果见下方新卡片。</font>",
  ])


def build_working_card(
  *,
  steps: list[ThinkingStep] | None = None,
  elapsed: int = 0,
  has_tool_calls: bool | None = None,
  current_tool: str = "",
  chat_id: str = "",
  stop_action: str = "__stop__",
  meeting: MeetingControls | None = None,
  status_notice: str = "",
  rate_limit_notice: str = "",
  compact_notice: str = "",
  answered_questions: list["AnsweredQuestion"] | None = None,
  pending_question: "PendingQuestion | None" = None,
  summary: str = "",
) -> JsonObject:
  """Build the working-phase card — the entity card, on every path.

  Both the main turn and a /fork branch render through this one builder, so
  a chat cannot show a legacy-looking working card on one path and an entity
  card on another (the fork used to call ``build_turn_card`` unconditionally
  and every branch card carried the grey header — 2026-12-13,
  oc_9d7ad8e2…).

  It is a thin alias for :func:`build_entity_working_card` kept as the single
  call site both renderers name. There is no ``entity`` switch: the legacy
  working-card transport was removed, and a daemon without the CardKit scope
  refuses to start (``preflight.announce_cardkit_capability``). The FINAL
  cards (done / error / stopped) still use the canonical
  :func:`build_turn_card`, which is transport-neutral.
  """
  return build_entity_working_card(
    steps=steps,
    elapsed=elapsed,
    has_tool_calls=has_tool_calls,
    current_tool=current_tool,
    chat_id=chat_id,
    stop_action=stop_action,
    meeting=meeting,
    status_notice=status_notice,
    rate_limit_notice=rate_limit_notice,
    compact_notice=compact_notice,
    answered_questions=answered_questions,
    pending_question=pending_question,
    summary=summary,
  )


def build_turn_card(
  phase: str,
  *,
  body: str = "",
  body_segments: list[str] | None = None,
  steps: list[ThinkingStep] | None = None,
  current_tool: str = "",
  elapsed: int = 0,
  has_tool_calls: bool | None = None,
  usage: JsonObject | None = None,
  chat_id: str = "",
  stop_action: str = "__stop__",
  status_notice: str = "",
  rate_limit_notice: str = "",
  compact_notice: str = "",
  answered_questions: list["AnsweredQuestion"] | None = None,
  pending_question: "PendingQuestion | None" = None,
  part_label: str = "",
) -> JsonObject:
  """Build a unified turn card for any phase.

  phase: "working" | "continued" | "stopping" | "stopped" | "done" | "error"

  Headers: only the states that ARE the message carry one — working (the
  legacy transport's elapsed clock lives there), continued ("Earlier
  progress" labels a frozen part), stopping/stopped and error. A ``done``
  card has NO header: the answer is the content, and a green "Done ✓" band
  only echoed it. ``is_done_card`` recognises a finished card structurally.
  body:  for done/error — final response or error message
  body_segments: for a turn that answered MORE than one question (a steer
    starts a second query), the answers in order, rendered as separate
    markdown blocks divided by a rule. Overrides ``body``.
  steps: unified thinking timeline (text + tool entries in order)
  status_notice: short blue banner shown above the working state as a
    live "what's happening now" hint (only rendered in working/stopping/
    stopped). Used to explain a silent stretch before first-token — e.g. a
    recall turn reading a past transcript. Callers clear it once real
    progress streams so it doesn't linger as stale.
  rate_limit_notice: short banner shown above the working state to flag
    upstream rate-limit pressure (only rendered in working/stopping/stopped).
  compact_notice: the grey context-compaction info line — rendered AFTER
    the Thinking panel (its own addressable element on the entity working
    card) so the info text sits below thinking, while still visible without
    expanding the panel.
  answered_questions: previously-answered AskUserQuestion entries, shown
    as a compact ``❓ <header> → ✅ <answer>`` block near the top of the
    card in every phase. Persists through working/done so the user can
    see what they picked for the rest of the turn.
  pending_question: an in-flight AskUserQuestion, rendered inline with
    its option buttons in the working phase only. Stopping/stopped/done/
    error drop it (the loop has ended).
  part_label: optional title suffix for multi-card turn segments.
  """
  steps = steps or []
  answered_questions = answered_questions or []
  elements: list[JsonObject] = []
  if phase in ("done", "error"):
    if has_tool_calls is None:
      has_tool_calls = any(step.kind == "tool" for step in steps)
    title = turn_duration_title(elapsed, has_tool_calls=has_tool_calls, finished=True)
    duration = _collapsible_thinking(steps, title=title) if steps else _note_element(title)
    elements.append(duration)

  if phase == "working":
    elements = _working_elements(
      steps=steps, current_tool=current_tool,
      include_stop_button=True, chat_id=chat_id,
      stop_action=stop_action,
      status_notice=status_notice,
      rate_limit_notice=rate_limit_notice,
      compact_notice=compact_notice,
      answered_questions=answered_questions,
      pending_question=pending_question,
      # LEGACY transport only (the entity card replaces this panel with a
      # daemon-owned toggle, see build_entity_working_card). The legacy
      # working card is PATCHed whole while the turn runs, and the panel's
      # open/closed state is client-local, so a collapsed panel snaps shut
      # on the next PATCH. Open is the least-bad state there: the user
      # cannot close it, but at least they can read it.
      thinking_expanded=True,
    )
    title = _elapsed_title(elapsed)
    header: JsonObject | None = {
      "title": {"tag": "plain_text", "content": title},
      "template": "grey",
    }

  elif phase == "continued":
    elements = _working_elements(
      steps=steps,
      current_tool=current_tool,
      include_stop_button=False,
      status_notice=status_notice,
      rate_limit_notice=rate_limit_notice,
      compact_notice=compact_notice,
      answered_questions=answered_questions,
      pending_question=None,
    )
    if not elements:
      elements.append(_note_element("continued in the next card"))
    title = "Earlier progress"
    if part_label:
      title = f"{title} · {part_label}"
    header = {
      "title": {"tag": "plain_text", "content": title},
      "template": "grey",
    }

  elif phase == "stopping":
    elements = _working_elements(
      steps=steps, current_tool=current_tool,
      include_stop_button=False,
      status_notice=status_notice,
      rate_limit_notice=rate_limit_notice,
      compact_notice=compact_notice,
      answered_questions=answered_questions,
      pending_question=None,
    )
    header = {
      "title": {"tag": "plain_text", "content": "Stopping..."},
      "template": "orange",
    }

  elif phase == "stopped":
    elements = _working_elements(
      steps=steps, current_tool=current_tool,
      include_stop_button=False,
      status_notice=status_notice,
      rate_limit_notice=rate_limit_notice,
      compact_notice=compact_notice,
      answered_questions=answered_questions,
      pending_question=None,
    )
    header = {
      "title": {"tag": "plain_text", "content": "Stopped"},
      "template": "grey",
    }

  elif phase == "done":
    # Answered questions sit above the model's final response so the
    # decisions the user made stay visible in the terminal card.
    if answered_questions:
      elements.append(_answered_questions_element(answered_questions))
    # Final response (inline). Multiple segments = the turn answered more
    # than one question (a steer split it into two queries); each answer
    # stays visible instead of all but the last sinking into the timeline.
    if body_segments:
      for idx, segment in enumerate(body_segments):
        if idx:
          elements.append({"tag": "hr"})
        elements.extend(rich_elements(segment))
    elif body:
      elements.extend(rich_elements(body))
    # Compaction info stays below the timeline and response.
    if compact_notice:
      elements.append({
        "tag": "markdown",
        "content": f"<font color='grey'>{compact_notice}</font>",
      })
    usage_text = _usage_text(usage or {})
    if usage_text:
      elements.append(_note_element(usage_text))
    header = None

  elif phase == "error":
    # Answered questions sit above the error message — they explain what
    # the user picked before the failure.
    if answered_questions:
      elements.append(_answered_questions_element(answered_questions))
    # Error message (inline)
    if body:
      elements.extend(rich_elements(body))
    # Red header
    header = {
      "title": {"tag": "plain_text", "content": "Error"},
      "template": "red",
    }

  else:
    raise ValueError(f"Unknown phase: {phase}")

  config = _card_config(elements)
  if phase == "done":
    excerpts = map(turn_summary, body_segments or [body])
    config["summary"] = {"content": next(filter(None, excerpts), "Done.")}
  card: JsonObject = {
    "schema": "2.0",
    "config": config,
    "body": {"direction": "vertical", "elements": elements},
  }
  if header:
    card["header"] = header
  return card


# Lark's message API strips text_size and reassigns element_id. Read the
# visible title, and accept the old footer on cards sent by earlier versions.
_DONE_TITLE = r"(?:Worked|Thought) for (?:\d+m )?\d+s"
_DONE_TITLE_RE = re.compile(_DONE_TITLE)
_DONE_NOTE_RE = re.compile(rf"<font color=['\"]grey['\"]>{_DONE_TITLE}</font>")
_DONE_FOOTER_RE = re.compile(r"^<font color=['\"]grey['\"]>(\d+m )?\d+s\b")


def is_done_card(card: JsonObject) -> bool:
  """True when ``card`` is the FINAL card of a completed turn.

  The headerless card starts with the past-tense duration title. Keep this
  in sync with the standalone e2e harness.
  """
  if card.get("header"):
    return False
  body = card.get("body")
  if not isinstance(body, dict):
    return False
  elements = body.get("elements")
  if not isinstance(elements, list) or not elements:
    return False
  first = elements[0]
  if isinstance(first, dict):
    if first.get("tag") == "collapsible_panel":
      header = first.get("header")
      title = header.get("title") if isinstance(header, dict) else None
      content = title.get("content") if isinstance(title, dict) else None
      if isinstance(content, str) and _DONE_TITLE_RE.fullmatch(content):
        return True
    elif first.get("tag") == "markdown":
      content = first.get("content")
      if isinstance(content, str) and _DONE_NOTE_RE.fullmatch(content):
        return True
  last = elements[-1]
  if not isinstance(last, dict) or last.get("tag") != "markdown":
    return False
  content = last.get("content")
  return isinstance(content, str) and bool(_DONE_FOOTER_RE.match(content))


def _shell_status_title(phase: str) -> tuple[str, str]:
  if phase == "running":
    return "Shell running", "grey"
  if phase == "done":
    return "Shell done", "green"
  if phase == "failed":
    return "Shell failed", "red"
  if phase == "timeout":
    return "Shell timed out", "orange"
  if phase == "aborted":
    return "Shell aborted", "grey"
  return "Shell error", "red"


def _shell_tail(stdout: str, stderr: str, limit: int = 12_000) -> str:
  parts: list[str] = []
  if stdout:
    parts.append("stdout:\n" + stdout)
  if stderr:
    parts.append("stderr:\n" + stderr)
  text = "\n\n".join(parts)
  if not text:
    return ""
  if len(text) > limit:
    text = f"... {len(text) - limit} chars omitted ...\n{text[-limit:]}"
  return text


def build_shell_card(
  phase: str,
  *,
  job_id: str,
  command: str,
  cwd: str,
  elapsed: int,
  inject_context: bool,
  chat_id: str = "",
  exit_code: int | None = None,
  stdout: str = "",
  stderr: str = "",
) -> JsonObject:
  """Build a Card V2 shell job card with optional Abort action."""
  title, color = _shell_status_title(phase)
  elements: list[JsonObject] = []
  mode = "injects next turn" if inject_context else "no context injection"
  elements.append({
    "tag": "markdown",
    "content": (
      f"`$ {command}`\n\n"
      f"<font color='grey'>cwd: `{cwd}` · job: `{job_id}` · {mode}</font>"
    ),
  })
  status_parts = [_elapsed_text(elapsed)]
  if exit_code is not None:
    status_parts.append(f"exit {exit_code}")
  if phase == "timeout":
    status_parts.append("interactive commands are not supported")
  elements.append(_note_element(" | ".join(status_parts)))
  tail = _shell_tail(stdout, stderr)
  if tail:
    tail = tail.replace("```", "` ` `")
    elements.append({
      "tag": "markdown",
      "content": "```\n" + _escape_md(tail) + "\n```",
    })
  elif phase == "running":
    elements.append({
      "tag": "markdown",
      "content": "<font color='grey'>Waiting for output...</font>",
    })
  if phase == "running":
    elements.append(_shell_abort_button(job_id, chat_id))
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": title},
      "template": color,
    },
    "body": {"direction": "vertical", "elements": elements},
  }


# ---------------------------------------------------------------------------
# Simple card builders (for commands, errors, status)
# ---------------------------------------------------------------------------

def _buttons_row(
  buttons: list[tuple[str, str, str]],
  chat_id: str = "",
) -> JsonObject:
  """Build a column_set row of buttons (Card V2 compatible)."""
  columns: list[JsonObject] = []
  for label, action_value, button_type in buttons:
    columns.append({
      "tag": "column",
      "width": "auto",
      "vertical_align": "top",
      "elements": [{
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": button_type,
        "value": {"action": action_value, "chat_id": chat_id},
      }],
    })
  return {
    "tag": "column_set",
    "flex_mode": "none",
    "background_style": "default",
    "columns": columns,
  }


def build_card(
  title: str,
  body: str = "",
  color: str = "blue",
  buttons: list[tuple[str, str, str]] | None = None,
  chat_id: str = "",
  note: str = "",
) -> JsonObject:
  """Build a simple Card V2 for non-turn messages."""
  elements: list[JsonObject] = []
  if body and body.strip():
    elements.append({"tag": "markdown", "content": body})
  if buttons:
    elements.append(_buttons_row(buttons, chat_id))
  if note:
    elements.append(_note_element(note))
  card: JsonObject = {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": title},
      "template": color,
    },
    "body": {"direction": "vertical", "elements": elements},
  }
  return card


def build_visualization_card(preview: Preview, thumbnail_key: str = "") -> JsonObject:
  """Build the fixed layout for an interactive preview attachment."""
  header: JsonObject = {
    "template": "blue",
    "title": {"tag": "plain_text", "content": preview.title},
  }
  if not thumbnail_key:
    header["icon"] = {"tag": "standard_icon", "token": "app-default_outlined"}
  elements: list[JsonObject] = []
  description: JsonObject = {
    "tag": "div",
    "text": {"tag": "plain_text", "content": preview.description},
  }
  if thumbnail_key:
    image: JsonObject = {
      "tag": "img",
      "img_key": thumbnail_key,
      "scale_type": "fit_horizontal",
      "alt": {"tag": "plain_text", "content": preview.thumbnail_alt or preview.title},
    }
    if preview.description:
      elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "columns": [
          {"tag": "column", "width": "96px", "vertical_align": "center", "elements": [image]},
          {"tag": "column", "width": "weighted", "weight": 1,
           "vertical_align": "center", "elements": [description]},
        ],
      })
    else:
      elements.append(image)
  elif preview.description:
    elements.append(description)
  action: JsonObject = {"tag": "plain_text", "content": preview.button_label or "Open preview"}
  if not preview.button_label:
    action["i18n_content"] = {"en_us": "Open preview", "zh_cn": "打开预览"}
  elements.extend([{
    "tag": "button",
    "text": action,
    "type": "primary",
    "width": "fill",
    "behaviors": [{
      "type": "open_url", "pc_url": preview.app_link, "default_url": preview.browser_url,
    }],
  }, {
    "tag": "markdown",
    "content": f"[Open in browser]({preview.browser_url})",
    "i18n_content": {"zh_cn": f"[在浏览器打开]({preview.browser_url})"},
  }])
  return {
    "schema": "2.0",
    "config": {"width_mode": "compact", "summary": {"content": preview.title}},
    "header": header,
    "body": {"elements": elements},
  }


def build_form_select(title: str, options: list[dict[str, str]],
                      chat_id: str = "") -> JsonObject:
  """Build a card with select dropdown.

  Each option should have 'text' and 'value' keys.
  """
  select_options = [
    {"text": {"tag": "plain_text", "content": opt["text"]},
     "value": opt["value"]}
    for opt in options
  ]
  elements: list[JsonObject] = [
    {
      "tag": "select_static",
      "placeholder": {"tag": "plain_text", "content": "Select..."},
      "options": select_options,
      "value": {"action": "form_select", "chat_id": chat_id},
    },
  ]
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": title},
      "template": "blue",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_model_picker_card(
  options: list[tuple[str, str]],
  *,
  current_model: str,
  current_agent: str,
  chat_id: str = "",
  info: str = "",
  hint: str = "",
) -> JsonObject:
  return _build_submit_picker_card(
    options, field="model", title="Switch Model", placeholder="Pick a model...",
    summary=f"Current model: **{current_model}** (agent **{current_agent}**)",
    chat_id=chat_id, info=info, hint=hint,
  )


def build_effort_picker_card(
  options: list[tuple[str, str]], *, summary: str, chat_id: str, info: str = "",
) -> JsonObject:
  return _build_submit_picker_card(
    options, field="effort", title="Reasoning Effort", placeholder="Pick an effort level...",
    summary=summary, chat_id=chat_id, info=info,
  )


def _build_submit_picker_card(
  options: list[tuple[str, str]], *, field: str, title: str, placeholder: str,
  summary: str, chat_id: str, info: str, hint: str = "",
) -> JsonObject:
  """Build a Lark V2 select whose value is delivered with the form submit."""
  select_options = [
    {
      "text": {"tag": "plain_text", "content": label},
      "value": f"{field}_switch:{option}",
    }
    for label, option in options
  ]
  form_elements: list[JsonObject] = [
    {
      "tag": "select_static",
      "name": field,
      "placeholder": {"tag": "plain_text", "content": placeholder},
      "options": select_options,
    },
    # Submit button — exact Card JSON 2.0 form-submit shape from the official
    # docs (feishu-cards/card-json-v2-components → button + form container):
    #   - ``form_action_type: "submit"`` is the field that submits the form
    #     (NOT ``action_type``);
    #   - the submit button is a DIRECT child of the form (nesting it in a
    #     column_set means Lark doesn't treat it as the form's submit
    #     trigger — clicking fires nothing → 200530 "callback not received");
    #   - the submit button MUST have a ``name``. The official callback
    #     payload puts the button's name in ``action.name`` and ONLY the data
    #     components (the select) in ``action.form_value``, so a named submit
    #     does NOT pollute form_value — the select still arrives as the single
    #     ``{"model": "model_switch:<name>"}`` entry the relay routes on.
    {
      "tag": "button",
      "text": {"tag": "plain_text", "content": "Submit"},
      "type": "primary",
      "form_action_type": "submit",
      "name": "submit",
      "value": {"action": f"{field}_picker_submit", "chat_id": chat_id},
    },
  ]
  elements: list[JsonObject] = [
    {"tag": "markdown", "content": summary},
    {
      "tag": "form",
      "name": f"{field}_picker_form",
      "elements": form_elements,
    },
  ]
  # Picker details can span paragraphs, so render them as plain markdown.
  if info:
    elements.append({"tag": "markdown", "content": info})
  # One-line footer hint — safe to grey-wrap.
  if hint:
    elements.append(_note_element(hint))
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": title},
      "template": "blue",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_model_switched_card(
  *,
  agent: str,
  model: str,
  ok: bool = True,
  attempted: str = "",
  reason: str = "",
) -> JsonObject:
  """Build the locked, post-submit replacement for the /model picker.

  Once a model is picked and submitted the picker rewrites itself into
  this static card — no dropdown, no Submit button — so it can't be
  re-submitted with a now-stale model list (e.g. after the user has
  since switched agent). To change model again the user runs ``/model``
  for a fresh picker.

  ``ok=True``: the switch landed; prominently shows the current agent +
  model. ``ok=False``: the submitted ``attempted`` model was rejected
  (typically because the agent changed under a stale picker); shows the
  unchanged current agent + model plus ``reason``.
  """
  if ok:
    header_title = "✅ Model Switched"
    template = "green"
    lines = [
      f"**Agent:** {_escape_md(agent)}",
      f"**Model:** {_escape_md(model)}",
    ]
  else:
    header_title = "⚠️ Model Not Switched"
    template = "orange"
    lines = []
    if attempted:
      lines.append(f"Couldn't switch to **{_escape_md(attempted)}**.")
    if reason:
      lines.append(_escape_md(reason))
    lines.append(f"**Current agent:** {_escape_md(agent)}")
    lines.append(f"**Current model:** {_escape_md(model)}")
  elements: list[JsonObject] = [
    {"tag": "markdown", "content": "\n".join(lines)},
    _note_element("Run `/model` for a fresh picker."),
  ]
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": header_title},
      "template": template,
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_agent_picker_card(
  options: list[tuple[str, str]],
  *,
  current_agent: str,
  current_model: str,
  chat_id: str = "",
  info: str = "",
  hint: str = "",
) -> JsonObject:
  """Build the interactive `/agent` picker card.

  Mirrors ``build_model_picker_card`` exactly: a Lark V2 ``form`` with a
  ``select_static`` dropdown of the three CodingAgent kinds plus a
  ``form_action_type: "submit"`` button. Option values carry the
  ``agent_switch:<name>`` discriminator so the daemon's card.action handler
  can route the form-submit back to the agent-switch flow without colliding
  with ``model_switch:`` (or any other) prefix.

  Same V2 / ``<font>`` constraints as the model picker — ``info`` goes
  through plain markdown (multi-line allowed), ``hint`` through the grey
  note element (single line, no raw HTML).
  """
  select_options = [
    {
      "text": {"tag": "plain_text", "content": label},
      "value": f"agent_switch:{agent_name}",
    }
    for label, agent_name in options
  ]
  summary = (
    f"Current agent: **{current_agent}** "
    f"(model **{current_model}**)"
  )
  form_elements: list[JsonObject] = [
    {
      "tag": "select_static",
      "name": "agent",
      "placeholder": {"tag": "plain_text", "content": "Pick an agent..."},
      "options": select_options,
    },
    # Same exact submit-button shape as the model picker — see that card's
    # docstring for why ``form_action_type``, the button ``name`` and the
    # direct-child placement all matter for Lark to fire the callback.
    {
      "tag": "button",
      "text": {"tag": "plain_text", "content": "Submit"},
      "type": "primary",
      "form_action_type": "submit",
      "name": "submit",
      "value": {"action": "agent_picker_submit", "chat_id": chat_id},
    },
  ]
  elements: list[JsonObject] = [
    {"tag": "markdown", "content": summary},
    {
      "tag": "form",
      "name": "agent_picker_form",
      "elements": form_elements,
    },
  ]
  if info:
    elements.append({"tag": "markdown", "content": info})
  if hint:
    elements.append(_note_element(hint))
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": "Switch Agent"},
      "template": "blue",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_agent_switched_card(
  *,
  agent: str,
  model: str,
  ok: bool = True,
  attempted: str = "",
  reason: str = "",
  info: str = "",
) -> JsonObject:
  """Build the locked, post-submit replacement for the /agent picker.

  After the user submits the picker we PATCH the card into this static
  form — no dropdown, no Submit button — so the same picker can't be
  re-submitted with a now-stale selection. ``ok=False`` is used for
  unknown-agent rejections (the only invalid case for /agent, since the
  three valid kinds are fixed by ``agent_factory``).
  """
  if ok:
    header_title = "✅ Agent Switched"
    template = "green"
    lines = [
      f"**Agent:** {_escape_md(agent)}",
      f"**Model:** {_escape_md(model)}",
    ]
  else:
    header_title = "⚠️ Agent Not Switched"
    template = "orange"
    lines = []
    if attempted:
      lines.append(f"Couldn't switch to **{_escape_md(attempted)}**.")
    if reason:
      lines.append(_escape_md(reason))
    lines.append(f"**Current agent:** {_escape_md(agent)}")
    lines.append(f"**Current model:** {_escape_md(model)}")
  elements: list[JsonObject] = [
    {"tag": "markdown", "content": "\n".join(lines)},
  ]
  if info:
    elements.append({"tag": "markdown", "content": info})
  elements.append(_note_element("Run `/agent` for a fresh picker."))
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": header_title},
      "template": template,
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_session_picker_card(
  options: list[tuple[str, str]],
  *,
  chat_id: str = "",
  info: str = "",
  hint: str = "",
) -> JsonObject:
  """Build the interactive `/session recall` picker card.

  Feishu Card V2 has no radio-group component, and a ``select_static``
  dropdown collapses each session to a single cramped line. So instead of
  a form, each session is rendered as its own block — a multi-line
  markdown description followed by a dedicated **Recall** button — giving
  the user the full per-session detail (uuid · agent · model · age +
  prompt preview) before picking one. Clicking a button fires a plain
  ``card.action.trigger`` whose ``value.action`` is
  ``session_recall:<uuid>`` — the same discriminator the daemon already
  routes on (relay button_action → action_value['action']), so no separate
  submit step is needed. ``session_recall:`` is in the relay's
  BOT_OWNED_CARD_PREFIXES, so the click is toast-only (no "Selected:"
  flash) while the daemon PATCHes this card to its locked state.

  ``options`` is ``(description_markdown, uuid)`` pairs, newest first;
  ``description_markdown`` is the multi-line block shown above each
  button. Same V2 / ``<font>`` constraints as the other cards — ``info``
  is plain markdown (multi-line allowed); ``hint`` is the grey one-line note.
  """
  elements: list[JsonObject] = [
    {"tag": "markdown", "content": "Pick a past session to recall:"},
  ]
  for idx, (description, uuid) in enumerate(options):
    if idx > 0:
      elements.append({"tag": "hr"})
    elements.append({"tag": "markdown", "content": description})
    # One Recall button per session — a plain (non-form) button so the
    # click itself recalls; value.action carries the routing discriminator.
    elements.append(_buttons_row(
      [("Recall", f"session_recall:{uuid}", "primary")], chat_id))
  if info:
    elements.append({"tag": "markdown", "content": info})
  if hint:
    elements.append(_note_element(hint))
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": "Recall Session"},
      "template": "blue",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_session_recalled_card(
  *,
  uuid: str,
  agent: str = "",
  model: str = "",
) -> JsonObject:
  """Build the locked, post-submit replacement for the /session recall picker.

  After the user submits we PATCH the picker into this static card — no
  dropdown, no Submit button — so the same pick can't be re-submitted.
  Recall itself is read-only (the actual summary arrives as a separate
  turn), so this is purely a "you picked X, recalling now" confirmation.
  """
  lines = [f"📖 Recalling session **{_escape_md(uuid[:8])}**…"]
  meta_bits = []
  if agent:
    meta_bits.append(f"**Agent:** {_escape_md(agent)}")
  if model:
    meta_bits.append(f"**Model:** {_escape_md(model)}")
  if meta_bits:
    lines.append(" · ".join(meta_bits))
  elements: list[JsonObject] = [
    {"tag": "markdown", "content": "\n".join(lines)},
    _note_element("Run `/session recall` for a fresh picker."),
  ]
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": "Recall Session"},
      "template": "green",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_form_input(title: str, placeholder: str = "",
                     chat_id: str = "") -> JsonObject:
  """Build a card with text input."""
  elements: list[JsonObject] = [
    {
      "tag": "input",
      "name": "user_input",
      "placeholder": {"tag": "plain_text", "content": placeholder or "Type here..."},
      "value": {"action": "form_input", "chat_id": chat_id},
    },
  ]
  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": title},
      "template": "blue",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_ask_user_question_card(
  questions: list[JsonObject],
  chat_id: str,
  nonce: str,
  answers: dict[int, object] | None = None,
) -> JsonObject:
  """Standalone AskUserQuestion card — used only as a fallback when the
  working turn card hasn't been created yet (or its creation failed).

  In the normal path the question is embedded directly into the working
  turn card via ``build_turn_card(..., pending_question=...)`` and there
  is no separate card. This builder exists so the askq handler can still
  deliver a usable UI when there is no turn card to embed into.

  Action strings: ``askq:{nonce}:{qidx}:{oidx}`` for option clicks,
  ``askq:{nonce}:{qidx}:other`` for the "Other" fallback, and
  ``askq:{nonce}:{qidx}:done`` for multi-select Submit.
  """
  from .channel import PendingQuestion

  pending = PendingQuestion(
    questions=[q for q in questions if isinstance(q, dict)],
    answers=dict(answers or {}),
    nonce=nonce,
  )
  elements = _pending_question_elements(
    pending, chat_id,
    hint="Tap an option, or type your answer in chat. 10-min timeout.")

  return {
    "schema": "2.0",
    "config": {"update_multi": True},
    "header": {
      "title": {"tag": "plain_text", "content": "Question from Claude"},
      "template": "blue",
    },
    "body": {"direction": "vertical", "elements": elements},
  }


def build_markdown_card(content: str, title: str = "", color: str = "") -> JsonObject:
  """Build a Card V2 with markdown content."""
  return _markdown_card([content], title=title, color=color)


def build_meeting_transcript_card(
  meeting_details: str, transcript: str, *, incomplete: bool, reply_count: int,
  live: bool = False, draft: str = "", unfinished: bool = False,
  delivered_count: int | None = None, delivering: bool = False,
) -> JsonObject:
  """Use literal text so speech cannot turn into card markup or actions."""
  elements: list[JsonObject] = [
    {"tag": "div", "text": {"tag": "plain_text", "content": meeting_details}},
  ]
  if incomplete:
    elements.append(_note_element("语音连接中断，以下是已完成的转写。"))
  if unfinished:
    elements.append(_note_element("通话结束时还有未定稿的语音，以下仅保留已完成的转写。"))
  if live:
    elements.append({"tag": "div", "text": {
      "tag": "plain_text", "content": (transcript + ("\n\n" if transcript and draft else "") + draft)
      or "等待通话转写…",
    }})
  elif transcript:
    elements.append({
      "tag": "collapsible_panel",
      "expanded": False,
      "header": {"title": {"tag": "plain_text", "content": "展开转写"}},
      "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": transcript}}],
    })
  elif delivering:
    elements.append(_note_element(f"正在发送完整记录，共 {reply_count} 条。"))
  elif delivered_count is not None and delivered_count < reply_count:
    elements.append(_note_element(f"只确认送达 {delivered_count}/{reply_count} 条转写，请查看后续消息。"))
  elif reply_count:
    elements.append(_note_element(f"完整记录共 {reply_count} 条，请查看后续消息。"))
  else:
    elements.append(_note_element("没有已完成的转写。"))
  return {
    "schema": "2.0",
    "config": _card_config(elements),
    "header": {"title": {"tag": "plain_text", "content": "通话转写 · 进行中" if live else "语音对话记录"}},
    "body": {"direction": "vertical", "elements": elements},
  }


def build_sections_card(
  sections: list[str], title: str = "", color: str = "", note: str = "",
) -> JsonObject:
  """Build a Card V2 whose body is several markdown blocks split by rules.

  Used for a live Monitor's card: each section is one report and stays
  readable on its own instead of being merged into one wall of text. ``note``
  is a single-line grey footer (cadence, report count).
  """
  return _markdown_card(
    sections, title=title, color=color, separated=True, note=note)


def _markdown_card(
  sections: list[str], *, title: str = "", color: str = "",
  separated: bool = False, note: str = "",
) -> JsonObject:
  elements: list[JsonObject] = []
  for idx, section in enumerate(sections):
    if separated and idx:
      elements.append({"tag": "hr"})
    elements.extend(rich_elements(section))
  if note:
    elements.append(_note_element(note))
  card: JsonObject = {
    "schema": "2.0",
    "config": _card_config(elements),
    "body": {"direction": "vertical", "elements": elements},
  }
  if title:
    header: JsonObject = {"title": {"tag": "plain_text", "content": title}}
    if color:
      header["template"] = color
    card["header"] = header
  return card
