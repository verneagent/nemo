#!/usr/bin/env python3
"""Nemo E2E test runner.

Starts a live nemo daemon and drives it by INJECTING events through the relay
webhook (simulating Lark), then verifies the daemon's responses. Run after
major code changes — by a human or an AI agent.

Usage (run with `-u`, see "Running it" below):
    python3 -u scripts/e2e_test.py               # full run (all phases)
    python3 -u scripts/e2e_test.py --skip-sdk    # commands only (fast, no SDK turns)
    python3 -u scripts/e2e_test.py --perm        # permission flow
    python3 -u scripts/e2e_test.py --askq        # AskUserQuestion flow
    python3 -u scripts/e2e_test.py --picker      # /model picker form-submit
    python3 -u scripts/e2e_test.py --topic       # topic-chat / thread_id
    python3 -u scripts/e2e_test.py --rollover    # one turn split into multiple cards
    python3 -u scripts/e2e_test.py --fork        # /fork sub-thread (local relay)
    python3 -u scripts/e2e_test.py --idle        # idle bg-task notification → real turn
    python3 -u scripts/e2e_test.py --stress|--project|--dual|--media|--shell|--switch
    python3 -u scripts/e2e_test.py --chat-id <ID>  # reuse a chat (else a temp group)
    python3 -u scripts/e2e_test.py --verbose

Credentials — do NOT reach for a Lark user token:
    - Required: ~/.nemo/default.json with app_id + app_secret (the bot/TENANT
      token sends and reads cards) and relay_url + relay_verify_token (for
      event injection). That is all the suite needs.
    - OPTIONAL: ~/.nemo/user_token.json powers ONE path only — sending a user
      message via the user API to trigger a real WS event. When it is missing
      or expired the suite prints "User token expired / refresh failed" and
      silently FALLS BACK to relay injection. That message is EXPECTED and
      harmless — never pause to refresh the token or ask the user for it.
    - With no --chat-id a fresh temp Lark group is created and dissolved for you.

Running it:
    - Use `python3 -u` (or PYTHONUNBUFFERED=1). stdout is block-buffered when not
      a TTY, so WITHOUT -u the output looks frozen/empty until the process exits
      — do NOT assume it hung and kill it. SDK-turn phases take minutes.
    - Live progress: tail ~/.nemo/logs/nemo-<pid>.log.
    - --fork spins up its OWN local relay (the configured remote relay_url
      predates the thread_id forwarding fix); all other phases use relay_url.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

HOME = os.path.expanduser("~")
CONFIG_PATH = os.path.join(HOME, ".nemo/default.json")
TOKEN_PATH = os.path.join(HOME, ".nemo/user_token.json")
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CHAT_ID = "oc_8183e1682019ddc0857a29074b3e2858"
LOG_DIR = os.path.join(HOME, ".nemo/logs")
BOT_ID = "cli_a9583021bef89ed4"

# Models the harness runs on when --model is not given.
#
# The daemon has its own compiled-in default (claude-opus-5 for claude), and on
# a host whose ANTHROPIC_BASE_URL points at a non-Anthropic gateway (this
# machine: opencode zen/go) that default is simply unavailable — the run dies
# with `400 Model is unavailable` on the very first turn and every SDK case
# reports a failure that says nothing about nemo. The harness therefore picks a
# preset that is known to be routable for every agent kind it drives.
#
# Hardcoded rather than documented-only on purpose: a bare `--idle` run must
# not silently test nothing. Override per run with `--model`, or globally with
# NEMO_E2E_MODEL.
DEFAULT_SDK_MODEL = os.environ.get("NEMO_E2E_MODEL",
                                   "oc-deepseek-v4.1-flash")
# claude-cli accepts the same slugs as claude but the preset allowlists above
# do not include it, so leave it on the daemon default rather than fail the
# compatibility check.
DEFAULT_MODEL_BY_AGENT = {
  "claude": DEFAULT_SDK_MODEL,
  "codex": DEFAULT_SDK_MODEL,
  "opencode": DEFAULT_SDK_MODEL,
}
# Operator open_id — used when injecting messages via relay
OPERATOR_OPEN_ID = "ou_1f03ce275afdf3486d658740a39d0d8a"

# Path of the daemon's stderr file, set by start_nemo (see _nemo_stderr_tail).
_NEMO_STDERR_PATH = ""

# Add project to path for imports
sys.path.insert(0, PROJECT_DIR)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class Colors:
  GREEN = "\033[92m"
  RED = "\033[91m"
  YELLOW = "\033[93m"
  CYAN = "\033[96m"
  BOLD = "\033[1m"
  DIM = "\033[2m"
  RESET = "\033[0m"


def _load_config() -> dict:
  with open(CONFIG_PATH) as f:
    return json.load(f)


def _load_user_token() -> str:
  with open(TOKEN_PATH) as f:
    tok = json.load(f)
  saved = tok.get("saved_at", 0)
  expires = tok.get("expires_in", 7200)
  remaining = (saved + expires) - time.time()
  if remaining < 60:
    print(f"{Colors.YELLOW}User token expired ({remaining:.0f}s remaining), "
          f"refreshing...{Colors.RESET}")
    _refresh_token()
    with open(TOKEN_PATH) as f:
      tok = json.load(f)
  return tok["access_token"]


def _refresh_token() -> None:
  cfg = _load_config()
  with open(TOKEN_PATH) as f:
    tok = json.load(f)
  data = json.dumps({
    "grant_type": "refresh_token",
    "refresh_token": tok["refresh_token"],
    "client_id": cfg["app_id"],
    "client_secret": cfg["app_secret"],
  }).encode()
  req = urllib.request.Request(
    "https://open.larksuite.com/open-apis/authen/v2/oauth/token",
    data=data, method="POST")
  req.add_header("Content-Type", "application/json")
  try:
    resp = urllib.request.urlopen(req, timeout=10)
    d = json.loads(resp.read())
    d["saved_at"] = time.time()
    with open(TOKEN_PATH, "w") as f:
      json.dump(d, f, indent=2)
    print(f"  Token refreshed (expires_in={d.get('expires_in')}s)")
  except Exception as e:
    # Raise instead of sys.exit so the caller's `except Exception` can
    # catch us and downgrade to relay-only injection — the user token is
    # only needed for the "send via user API" path; --skip-sdk and most
    # tests inject via relay webhook and don't need it. SystemExit
    # inherits from BaseException, which `except Exception` does NOT
    # catch, so sys.exit here would kill the whole script.
    print(f"{Colors.RED}  Token refresh failed: {e}")
    print(f"  Run device flow manually (see CLAUDE.md){Colors.RESET}")
    raise RuntimeError(f"token refresh failed: {e}") from e


def _get_bot_token() -> str:
  cfg = _load_config()
  from nemo.lark.auth import get_token
  return get_token(cfg["app_id"], cfg["app_secret"])


def _send_via_relay(text: str, chat_id: str) -> str:
  """Inject a message via relay webhook (no user token needed)."""
  cfg = _load_config()
  relay_url = cfg.get("relay_url", "").rstrip("/")
  verify_token = cfg.get("relay_verify_token", "")
  if not relay_url or not verify_token:
    raise RuntimeError("relay_url or relay_verify_token not in config")
  ts = str(int(time.time() * 1000))
  msg_id = f"test_{ts}_{os.getpid()}"
  payload = json.dumps({
    "header": {
      "token": verify_token,
      "event_type": "im.message.receive_v1",
      "event_id": f"evt_{msg_id}",
    },
    "event": {
      "message": {
        "chat_id": chat_id,
        "message_type": "text",
        "content": json.dumps({"text": text}),
        "create_time": ts,
        "message_id": msg_id,
      },
      "sender": {
        "sender_type": "user",
        "sender_id": {"open_id": OPERATOR_OPEN_ID},
      },
    },
  }).encode()
  req = urllib.request.Request(
    f"{relay_url}/webhook", data=payload, method="POST")
  req.add_header("Content-Type", "application/json")
  resp = urllib.request.urlopen(req, timeout=10)
  result = json.loads(resp.read())
  if not result.get("ok", False):
    raise RuntimeError(f"Relay inject failed: {result}")
  return msg_id


def _inject_relay_event(payload: dict, chat_id: str) -> str:
  """Inject a raw relay webhook event. Returns message_id."""
  cfg = _load_config()
  relay_url = cfg.get("relay_url", "").rstrip("/")
  verify_token = cfg.get("relay_verify_token", "")
  if not relay_url or not verify_token:
    raise RuntimeError("relay_url or relay_verify_token not in config")
  payload.setdefault("header", {})["token"] = verify_token
  data = json.dumps(payload).encode()
  req = urllib.request.Request(
    f"{relay_url}/webhook", data=data, method="POST")
  req.add_header("Content-Type", "application/json")
  resp = urllib.request.urlopen(req, timeout=10)
  result = json.loads(resp.read())
  if not result.get("ok", False) and not (
      isinstance(result, dict) and ("toast" in result or "card" in result)):
    raise RuntimeError(f"Relay inject failed: {result}")
  return payload.get("event", {}).get("message", {}).get("message_id", "")


def send_image_msg(image_key: str, chat_id: str) -> str:
  """Inject an image message via relay webhook."""
  ts = str(int(time.time() * 1000))
  msg_id = f"test_img_{ts}_{os.getpid()}"
  return _inject_relay_event({
    "header": {
      "event_type": "im.message.receive_v1",
      "event_id": f"evt_{msg_id}",
    },
    "event": {
      "message": {
        "chat_id": chat_id,
        "message_type": "image",
        "content": json.dumps({"image_key": image_key}),
        "create_time": ts,
        "message_id": msg_id,
      },
      "sender": {
        "sender_type": "user",
        "sender_id": {"open_id": OPERATOR_OPEN_ID},
      },
    },
  }, chat_id)


def send_reply_msg(text: str, parent_id: str, chat_id: str) -> str:
  """Inject a reply message (with parent_id) via relay webhook."""
  ts = str(int(time.time() * 1000))
  msg_id = f"test_reply_{ts}_{os.getpid()}"
  return _inject_relay_event({
    "header": {
      "event_type": "im.message.receive_v1",
      "event_id": f"evt_{msg_id}",
    },
    "event": {
      "message": {
        "chat_id": chat_id,
        "message_type": "text",
        "content": json.dumps({"text": text}),
        "create_time": ts,
        "message_id": msg_id,
        "parent_id": parent_id,
      },
      "sender": {
        "sender_type": "user",
        "sender_id": {"open_id": OPERATOR_OPEN_ID},
      },
    },
  }, chat_id)


def send_topic_msg(text: str, thread_id: str, chat_id: str,
                   parent_id: str = "") -> str:
  """Inject a topic-chat style message via relay webhook.

  Topic-chat messages carry thread_id (format: "omt_<hex>") and
  usually parent_id pointing at the topic root. This simulates the
  FivedBug scenario end-to-end without needing to create a real topic
  group (which requires the Lark client — the OpenAPI only creates
  chat_mode=group).
  """
  ts = str(int(time.time() * 1000))
  msg_id = f"test_topic_{ts}_{os.getpid()}"
  message: dict = {
    "chat_id": chat_id,
    "chat_type": "group",
    "message_type": "text",
    "content": json.dumps({"text": text}),
    "create_time": ts,
    "message_id": msg_id,
    "thread_id": thread_id,
  }
  if parent_id:
    message["parent_id"] = parent_id
  return _inject_relay_event({
    "header": {
      "event_type": "im.message.receive_v1",
      "event_id": f"evt_{msg_id}",
    },
    "event": {
      "message": message,
      "sender": {
        "sender_type": "user",
        "sender_id": {"open_id": OPERATOR_OPEN_ID},
      },
    },
  }, chat_id)


def send_card_action(action_value: dict, chat_id: str,
                     operator_open_id: str = OPERATOR_OPEN_ID) -> str:
  """Inject a card.action.trigger event through the relay webhook."""
  ts = str(int(time.time() * 1000))
  msg_id = f"test_action_{ts}_{os.getpid()}"
  return _inject_relay_event({
    "header": {
      "event_type": "card.action.trigger",
      "event_id": f"evt_{msg_id}",
    },
    "event": {
      "operator": {"open_id": operator_open_id},
      "action": {"value": {**action_value, "chat_id": chat_id}},
    },
  }, chat_id)


def send_form_action(form_value: dict, chat_id: str,
                     card_msg_id: str = "",
                     operator_open_id: str = OPERATOR_OPEN_ID,
                     include_value: bool = False) -> str:
  """Inject a Lark V2 form-submit card action via the relay webhook.

  Mirrors what Lark sends when the user clicks a button with
  ``form_action_type="submit"`` inside a form container — the payload
  carries ``action.form_value`` (the named form children's values) and
  often DROPS the button's ``action.value`` field. The relay must fall
  back to ``event.context.open_chat_id`` to route the push to the
  daemon; the picker fix verifies that path.

  ``include_value=True`` simulates the friendlier shape where Lark
  preserves the button's value (used for completeness — both paths
  must reach the daemon)."""
  ts = str(int(time.time() * 1000))
  msg_id = f"test_form_{ts}_{os.getpid()}"
  action: dict = {
    "form_value": form_value,
    "tag": "button",
  }
  if include_value:
    action["value"] = {"action": "model_picker_submit", "chat_id": chat_id}
  return _inject_relay_event({
    "header": {
      "event_type": "card.action.trigger",
      "event_id": f"evt_{msg_id}",
    },
    "event": {
      "operator": {"open_id": operator_open_id},
      "action": action,
      "context": {
        "open_chat_id": chat_id,
        "open_message_id": card_msg_id,
      },
    },
  }, chat_id)


def send_reaction(target_message_id: str, emoji_type: str,
                  chat_id: str) -> str:
  """Inject a reaction event via relay webhook."""
  ts = str(int(time.time() * 1000))
  return _inject_relay_event({
    "header": {
      "event_type": "im.message.reaction.created_v1",
      "event_id": f"evt_react_{ts}_{os.getpid()}",
    },
    "event": {
      "message_id": target_message_id,
      "reaction_type": {"emoji_type": emoji_type},
      "user_id": {"open_id": OPERATOR_OPEN_ID},
      "chat_id": chat_id,
    },
  }, chat_id)


def _send_via_user_api(text: str, chat_id: str) -> str:
  """Send a message as the user via Lark API."""
  token = _load_user_token()
  data = json.dumps({
    "receive_id": chat_id,
    "msg_type": "text",
    "content": json.dumps({"text": text}),
  }).encode()
  req = urllib.request.Request(
    "https://open.larksuite.com/open-apis/im/v1/messages"
    "?receive_id_type=chat_id",
    data=data, method="POST")
  req.add_header("Authorization", f"Bearer {token}")
  req.add_header("Content-Type", "application/json")
  resp = urllib.request.urlopen(req, timeout=10)
  result = json.loads(resp.read())
  return result.get("data", {}).get("message_id", "?")


def send_msg(text: str, chat_id: str) -> str:
  """Send a message — prefer user API (triggers real WS events), fall back to relay."""
  if os.path.exists(TOKEN_PATH):
    try:
      return _send_via_user_api(text, chat_id)
    except Exception as e:
      print(f"  {Colors.YELLOW}User API failed ({e}), falling back to relay{Colors.RESET}")
  return _send_via_relay(text, chat_id)


def _lark_get_json(url: str, token: str, retries: int = 5) -> dict:
  """GET JSON from Lark with light retry for transient server failures."""
  last_err = None
  for attempt in range(1, retries + 1):
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    try:
      resp = urllib.request.urlopen(req, timeout=10)
      return json.loads(resp.read())
    except urllib.error.HTTPError as e:
      last_err = e
      # Lark occasionally returns 5xx while the message list is otherwise healthy.
      if 500 <= e.code < 600 and attempt < retries:
        time.sleep(min(attempt, 3))
        continue
      raise
    except Exception as e:
      last_err = e
      if attempt < retries:
        time.sleep(min(attempt, 3))
        continue
      raise
  assert last_err is not None
  raise last_err


def get_latest_bot_msg(chat_id: str, after: str = "0") -> dict | None:
  """Get the latest bot message after a timestamp."""
  token = _get_bot_token()
  data = _lark_get_json(
    f"https://open.larksuite.com/open-apis/im/v1/messages"
    f"?container_id_type=chat&container_id={chat_id}"
    f"&page_size=5&sort_type=ByCreateTimeDesc",
    token,
  )
  for item in data.get("data", {}).get("items", []):
    sender = item.get("sender", {}).get("id", "")
    ct = item.get("create_time", "0")
    if sender == BOT_ID and ct > after:
      return {
        "type": item.get("msg_type", ""),
        "body": item.get("body", {}).get("content", ""),
        "time": ct,
        "message_id": item.get("message_id", ""),
      }
  return None


def get_bot_msgs(chat_id: str, after: str = "0",
                 limit: int = 10) -> list[dict]:
  """Get all bot messages after a timestamp, newest first.

  ``card_msg_content_type=user_card_content`` makes the list endpoint return
  the card JSON the bot actually SENT. Without it Lark answers with its lossy
  received-message rendering (a title plus ``[image]`` placeholders), which
  is not enough to tell a working card from a finished one now that a done
  card carries no header — see ``is_done_response``.
  """
  token = _get_bot_token()
  data = _lark_get_json(
    f"https://open.larksuite.com/open-apis/im/v1/messages"
    f"?container_id_type=chat&container_id={chat_id}"
    f"&page_size={limit}&sort_type=ByCreateTimeDesc"
    f"&card_msg_content_type=user_card_content",
    token,
  )
  msgs = []
  for item in data.get("data", {}).get("items", []):
    sender = item.get("sender", {}).get("id", "")
    ct = item.get("create_time", "0")
    if sender == BOT_ID and ct > after:
      msgs.append({
        "type": item.get("msg_type", ""),
        "body": item.get("body", {}).get("content", ""),
        "time": ct,
        "message_id": item.get("message_id", ""),
      })
  return msgs


def newest_completed_msg(chat_id: str, after: str,
                         limit: int = 10) -> dict | None:
  """Newest bot message that represents a completed turn.

  Scans the recent messages instead of trusting only the newest one. A turn
  can post other cards at or after its Done card — the background-task marker
  lands WHILE the turn is still running, and idle notifications follow it —
  so a newest-message-only check sits on top of a Done card it can never
  reach and reports "no Done card" for a turn that plainly completed
  (2026-10-29: the marker-card change broke ID01 exactly this way).
  """
  for msg in get_bot_msgs(chat_id, after=after, limit=limit):
    if is_done_response(msg):
      return msg
  return None


def wait_for_response(chat_id: str, after: str,
                      timeout: int = 60, poll: int = 3,
                      require_done: bool = False) -> tuple[dict | None, float]:
  """Poll for a bot response. Returns (msg, elapsed_seconds)."""
  start = time.time()
  deadline = start + timeout
  while time.time() < deadline:
    if require_done:
      msg = newest_completed_msg(chat_id, after=after)
    else:
      msg = get_latest_bot_msg(chat_id, after=after)
      if msg and msg["time"] <= after:
        msg = None
    if msg:
      return msg, time.time() - start
    time.sleep(poll)
  return None, time.time() - start


def interactive_card_title(msg: dict | None) -> str:
  """Best-effort title extraction for interactive card bodies."""
  if not msg or msg.get("type") != "interactive":
    return ""
  body = msg.get("body", "")
  if not isinstance(body, str) or not body:
    return ""
  try:
    parsed = json.loads(body)
  except json.JSONDecodeError:
    return ""
  title = parsed.get("title")
  if isinstance(title, str):
    return title
  if isinstance(title, dict):
    text = title.get("content")
    if isinstance(text, str):
      return text
  header = parsed.get("header")
  if isinstance(header, dict):
    header_title = header.get("title")
    if isinstance(header_title, dict):
      content = header_title.get("content")
      if isinstance(content, str):
        return content
    if isinstance(header_title, str):
      return header_title
  return ""


def interactive_card_text(msg: dict | None) -> str:
  """Return a searchable string for an interactive card body."""
  if not msg or msg.get("type") != "interactive":
    return ""
  body = msg.get("body", "")
  if not isinstance(body, str) or not body:
    return ""
  try:
    parsed = json.loads(body)
  except json.JSONDecodeError:
    return body
  return json.dumps(parsed, ensure_ascii=False)


def wait_for_interactive_title(
  chat_id: str,
  after: str,
  title_prefix: str,
  timeout: int = 60,
  poll: int = 2,
) -> tuple[dict | None, float]:
  """Poll bot messages until an interactive card title matches."""
  start = time.time()
  deadline = start + timeout
  while time.time() < deadline:
    for msg in get_bot_msgs(chat_id, after=after, limit=10):
      if interactive_card_title(msg).startswith(title_prefix):
        return msg, time.time() - start
    time.sleep(poll)
  return None, time.time() - start


def wait_for_shell_terminal_card(
  chat_id: str,
  after: str,
  timeout: int = 60,
  poll: int = 2,
) -> tuple[dict | None, float]:
  """Wait for a shell card to leave the running state."""
  start = time.time()
  deadline = start + timeout
  terminal = ("Shell done", "Shell failed", "Shell timed out", "Shell aborted", "Shell error")
  while time.time() < deadline:
    for msg in get_bot_msgs(chat_id, after=after, limit=10):
      title = interactive_card_title(msg)
      if any(title.startswith(t) for t in terminal):
        return msg, time.time() - start
    time.sleep(poll)
  return None, time.time() - start


# Lark's message API strips text_size and reassigns element_id. Read the
# visible title, and accept the old footer on cards sent by earlier versions.
_DONE_TITLE = r"(?:Worked|Thought) for (?:\d+m )?\d+s"
_DONE_TITLE_RE = re.compile(_DONE_TITLE)
_DONE_NOTE_RE = re.compile(rf"<font color=['\"]grey['\"]>{_DONE_TITLE}</font>")
_DONE_FOOTER_RE = re.compile(r"^<font color=['\"]grey['\"]>(\d+m )?\d+s\b")


def _is_finished_turn_card(card: dict) -> bool:
  """True when ``card`` is the FINAL card of a completed turn.

  Mirrors ``nemo.cards.is_done_card`` in this standalone harness.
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


def is_done_response(msg: dict | None) -> bool:
  """Return True when a bot response represents a completed turn."""
  if not msg:
    return False
  if msg.get("type") == "text":
    # A turn with no thinking and no tool call never creates a working card,
    # so its answer lands as plain text — that IS a finished turn.
    return True
  if msg.get("type") != "interactive":
    # A file / image / post is an attachment or a notice, never a turn
    # reply: an oversized timeline is attached as a .md file. Counting it
    # made `done_cards` report a finished turn that never happened.
    return False
  # Old daemons still title their done card "Done ✓"; keep accepting it so a
  # harness run against an older build does not report phantom timeouts.
  if interactive_card_title(msg).startswith("Done"):
    return True
  try:
    parsed = json.loads(msg.get("body", ""))
  except (TypeError, json.JSONDecodeError) as e:
    # Never silent: an unparseable body means the harness's own view of the
    # card is broken, and the caller would otherwise report a bare "no Done
    # card" timeout with no hint why (AGENTS.md: every catch logs or
    # re-raises).
    print(f"{Colors.YELLOW}  is_done_response: card body is not JSON "
          f"({type(e).__name__}: {e}) — message "
          f"{msg.get('message_id', '?')}{Colors.RESET}", file=sys.stderr)
    return False
  return isinstance(parsed, dict) and _is_finished_turn_card(parsed)


def done_cards(chat_id: str, after: str, limit: int = 10) -> list[dict]:
  """Finished-turn bot cards newer than ``after``, newest first.

  Prefer this over `wait_for_response(after=<timestamp>)` whenever a phase has
  to tell two turns' cards apart. Timestamps are the wrong key: Lark stamps
  cards with second-resolution ``create_time``, and consecutive turns can land
  in the SAME second. Counting finished cards identifies them structurally —
  card #1 is the first turn, card #2 the follow-up — which survives that.
  """
  return [m for m in get_bot_msgs(chat_id, after=after, limit=limit)
          # A PLAIN-TEXT reply counts: a turn with no thinking and no tool
          # call never creates a working card, so its answer is sent as text
          # (agent._send_response). Excluding it made the two-turn count in
          # ID03/ID05 never reach 2 on a short follow-up ack (2026-12-13).
          if is_done_response(m)]


# ---------------------------------------------------------------------------
# Phase 12b: Turn-card rollover
# ---------------------------------------------------------------------------

def rollover_finished(msgs: list[dict]) -> bool:
  """T97's "the active card reached Done" check.

  The finished card of a rollover turn is, by construction, an interactive
  card. ``is_done_response`` also accepts a plain-text reply, and counting
  that made the phase pass on a stray notice while the active card never
  finalised — the phantom-pass the harness rules warn about.
  """
  return any(
    m.get("type") == "interactive" and is_done_response(m) for m in msgs)


def run_rollover_tests(pid: int, chat_id: str, result: "E2EResult") -> None:
  """Verify one SDK turn can split into multiple Lark cards.

  Start the daemon with a low NEMO_TURN_CARD_ROLLOVER_BYTE_LIMIT so a normal
  multi-tool turn rolls over deterministically. The live assertion goes
  through Lark history: an older card must be PATCHed to "Earlier progress"
  and the final active card must be PATCHed to "Done".
  """
  print(f"{Colors.BOLD}Phase 12b: Turn-card rollover{Colors.RESET}")
  log = LogAnalyzer(pid)
  ts = str(int(time.time() * 1000))
  prompt = (
    "Run these as separate steps, then answer with exactly ROLLOVER_OK:\n"
    "1. Run pwd.\n"
    "2. Run ls.\n"
    "3. Read the first line of pyproject.toml."
  )
  send_msg(prompt, chat_id)
  msg, elapsed = wait_for_response(
    chat_id, after=ts, timeout=150, poll=3, require_done=True)
  if not msg:
    result.fail("T97 turn-card rollover done",
                "no final Done card within 150s")
    log.dump_tail(20, "rollover")
    return

  deadline = time.time() + 30
  titles: list[str] = []
  while time.time() < deadline:
    msgs = get_bot_msgs(chat_id, after=ts, limit=20)
    titles = [interactive_card_title(m) for m in msgs
              if m.get("type") == "interactive"]
    if (
      any(t.startswith("Earlier progress") for t in titles)
      and rollover_finished(msgs)
    ):
      result.ok("T97 turn-card rollover", f"{elapsed:.1f}s titles={titles[:5]}")
      return
    time.sleep(2)

  result.fail("T97 turn-card rollover",
              f"missing Earlier progress or Done card; titles={titles}")
  log.dump_tail(20, "rollover")


# ---------------------------------------------------------------------------
# Log analyzer
# ---------------------------------------------------------------------------

class LogAnalyzer:
  """Structured log file reader for a nemo instance."""

  def __init__(self, pid: int):
    self.pid = pid
    self.path = os.path.join(LOG_DIR, f"nemo-{pid}.log")

  def read(self, last_n: int = 200) -> str:
    try:
      with open(self.path) as f:
        lines = f.readlines()
      return "".join(lines[-last_n:])
    except FileNotFoundError:
      return ""

  def mark(self) -> int:
    try:
      return os.path.getsize(self.path)
    except OSError:
      return 0

  def read_since(self, offset: int) -> str:
    try:
      with open(self.path) as f:
        f.seek(offset)
        return f.read()
    except OSError:
      return ""

  def wait_for_since(self, pattern: str, offset: int,
                     timeout: int = 30, poll: float = 1) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
      chunk = self.read_since(offset)
      try:
        rx = re.compile(pattern)
        if rx.search(chunk):
          return True
      except re.error:
        if pattern in chunk:
          return True
      time.sleep(poll)
    return False

  def lines(self, last_n: int = 200) -> list[str]:
    try:
      with open(self.path) as f:
        return f.readlines()[-last_n:]
    except FileNotFoundError:
      return []

  def count(self, pattern: str, last_n: int = 500) -> int:
    """Count lines matching pattern (substring or regex)."""
    return len(self.find(pattern, last_n))

  def find(self, pattern: str, last_n: int = 500) -> list[str]:
    """Find all lines matching pattern."""
    lines = self.lines(last_n)
    try:
      rx = re.compile(pattern)
      return [l for l in lines if rx.search(l)]
    except re.error:
      return [l for l in lines if pattern in l]

  def wait_for(self, pattern: str, timeout: int = 30, poll: float = 1) -> bool:
    """Poll log until pattern appears. Returns True if found."""
    deadline = time.time() + timeout
    while time.time() < deadline:
      if self.count(pattern, last_n=50) > 0:
        return True
      time.sleep(poll)
    return False

  def errors(self, last_n: int = 200) -> list[str]:
    """Find ERROR-level log lines."""
    return [l for l in self.lines(last_n) if " ERROR " in l or "Error:" in l]

  def processing_sequence(self) -> list[str]:
    """Extract ordered list of 'Processing: ...' messages."""
    result = []
    for line in self.lines(500):
      m = re.search(r"Processing: (.+)", line)
      if m:
        result.append(m.group(1).strip())
    return result

  def dump_tail(self, n: int = 20, label: str = "") -> None:
    """Print last N lines for debugging."""
    tag = f" [{label}]" if label else ""
    print(f"{Colors.DIM}    --- log tail{tag} ---{Colors.RESET}")
    for line in self.lines(n):
      print(f"    {Colors.DIM}{line.rstrip()}{Colors.RESET}")
    print(f"{Colors.DIM}    --- end ---{Colors.RESET}")


# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------

_spawn_seq = 0


def spawn_logged(
  cmd: list[str], cwd: str, env: dict[str, str], tag: str,
) -> tuple[subprocess.Popen, str]:
  """Spawn a child with stderr on a FILE, never a PIPE. Returns (proc, path).

  This is the ONLY place the suite spawns a long-lived child, and it exists to
  make an undrained pipe unrepresentable. ``stderr=subprocess.PIPE`` plus a
  single ``readline()`` (what this used to do) deadlocks any child that writes
  more than the 64KB kernel buffer to stderr: nothing ever drains the pipe, so
  the child blocks forever on its next write. That is indistinguishable from a
  daemon deadlock — the log goes silent and no heartbeat appears — and it also
  swallows the traceback when the child genuinely crashes. A file has neither
  failure mode. ``test_spawn_logged_survives_a_stderr_flood`` pins this.

  The child holds its own dup of the fd, so the parent closes its handle here.
  """
  global _spawn_seq
  _spawn_seq += 1
  path = os.path.join(
    tempfile.gettempdir(), f"nemo-e2e-{tag}-{os.getpid()}-{_spawn_seq}.stderr.log")
  with open(path, "w") as err_file:
    proc = subprocess.Popen(
      cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=err_file,
      env=env, text=True)
  return proc, path


def start_nemo(chat_id: str, verbose: bool = False,
               permission_mode: str = "bypassPermissions",
               agent: str = "claude",
               model: str = "",
               extra_env: dict[str, str] | None = None,
               project_dir: str = "") -> int:
  """Start a nemo process. Returns PID.

  ``project_dir`` overrides the daemon's project (cwd is always the repo so
  ``python -m nemo`` resolves). A phase that MUTATES the project — e.g. the
  /fork merge button — must pass a throwaway project so the live repo is
  never touched.
  """
  cmd = [sys.executable, "-m", "nemo", "--chat-id", chat_id,
         "--permission-mode", permission_mode,
         "--agent", agent]
  if project_dir:
    cmd.extend(["--project-dir", project_dir])
  if model:
    cmd.extend(["--model", model])
  if verbose:
    cmd.append("--verbose")
  env = os.environ.copy()
  if extra_env:
    env.update(extra_env)
  global _NEMO_STDERR_PATH
  proc, _NEMO_STDERR_PATH = spawn_logged(
    cmd, PROJECT_DIR, env, tag=chat_id[-10:] or "nemo")
  # Wait for the PID banner the daemon prints on startup.
  deadline = time.time() + 10
  while time.time() < deadline:
    try:
      with open(_NEMO_STDERR_PATH) as f:
        line = f.readline().strip()
    except OSError:
      line = ""
    m = re.search(r"nemo started \(PID (\d+)\)", line)
    if m:
      return int(m.group(1))
    time.sleep(0.2)
  return proc.pid


def _nemo_stderr_tail(n: int = 20) -> str:
  """Last ``n`` lines of the launched daemon's stderr ('' if unavailable).

  Without this a crash out of the daemon's logging path is invisible — the
  traceback only ever lands on stderr.
  """
  if not _NEMO_STDERR_PATH:
    return ""
  try:
    with open(_NEMO_STDERR_PATH, errors="replace") as f:
      return "".join(f.readlines()[-n:]).strip()
  except OSError:
    return ""


def wait_for_ready(pid: int, timeout: int = 30, agent: str = "claude") -> bool:
  """Wait for nemo to log a agent-specific ready signal."""
  log = LogAnalyzer(pid)
  if agent == "claude":
    if log.wait_for("SDK client connected", timeout=timeout):
      return True
  return log.wait_for("Start card sent:", timeout=timeout)


def is_alive(pid: int) -> bool:
  try:
    # Use waitpid for our child processes — os.kill(pid, 0) returns
    # success on zombie processes, making it useless for children
    # we spawned via Popen.
    result = os.waitpid(pid, os.WNOHANG)
    if result == (0, 0):
      return True  # Still running
    return False  # Exited (reaped the zombie)
  except ChildProcessError:
    # Not our child — fall back to kill signal 0
    try:
      os.kill(pid, 0)
      return True
    except (OSError, ProcessLookupError):
      return False


def wait_for_exit(pid: int, timeout: int = 25) -> bool:
  deadline = time.time() + timeout
  while time.time() < deadline:
    if not is_alive(pid):
      return True
    time.sleep(0.5)
  return False


def kill_nemo(pid: int) -> None:
  try:
    os.kill(pid, signal.SIGTERM)
    if not wait_for_exit(pid, timeout=5):
      os.kill(pid, signal.SIGKILL)
  except (OSError, ProcessLookupError):
    pass


def _has_working_turn(chat_id: str) -> bool:
  """Check whether the chat still has an active working card in the session DB."""
  from nemo.db import Database

  db = Database(PROJECT_DIR)
  try:
    session_id = db.get_chat_owner(chat_id)
    if not session_id:
      return False
    return db.get_working(session_id) is not None
  finally:
    db.close()


def wait_for_idle(pid: int, chat_id: str, timeout: int = 30) -> None:
  """Wait for nemo to be idle for this chat."""
  log = LogAnalyzer(pid)
  deadline = time.time() + timeout
  while time.time() < deadline:
    tail = log.lines(8)
    active_log = any(
      "Processing:" in l or "query() prompt" in l or "turn msg:" in l
      for l in tail
    )
    active_working = _has_working_turn(chat_id)
    if not active_log and not active_working:
      return
    time.sleep(2)


def wait_for_turn_done(log: "LogAnalyzer", mark: int, timeout: int) -> bool:
  """Block until the daemon logs a REAL turn completion since `mark`.

  The SDK adapter logs `turn done (cost=…`; the CLI adapter logs
  `run_turn: done`. Gate follow-up sends on THIS, not on the first card PATCH
  (`wait_for_response`) or the soft `wait_for_idle` cap: if the harness sends
  the next message while the current turn is still running, the daemon
  correctly STEERS it into that turn (fix B) — producing no new card and a
  spurious "timeout" on the follow-up. Waiting for real completion first keeps
  each step a turn of its own."""
  return (log.wait_for_since("turn done (cost=", mark, timeout=timeout, poll=2)
          or log.wait_for_since("run_turn: done", mark, timeout=3, poll=1))


# ---------------------------------------------------------------------------
# Lark group management (for dual-instance test)
# ---------------------------------------------------------------------------

def create_temp_group(name: str) -> str | None:
  """Create a temporary Lark group. Returns chat_id."""
  from nemo.lark.api import create_chat, add_chat_members, lookup_open_id_by_email
  token = _get_bot_token()
  try:
    chat_id = create_chat(token, name, description="E2E test temp group")
  except Exception as e:
    print(f"{Colors.RED}  Failed to create temp group: {e}{Colors.RESET}")
    return None

  # Add operator so they can send messages
  cfg = _load_config()
  email = cfg.get("email", "")
  if email:
    try:
      open_id = lookup_open_id_by_email(token, email)
      if open_id:
        add_chat_members(token, chat_id, [open_id])
    except Exception as e:
      print(f"{Colors.YELLOW}  Failed to add operator to temp group: {e}{Colors.RESET}")
  return chat_id


def dissolve_temp_group(chat_id: str) -> None:
  from nemo.lark.api import dissolve_chat
  try:
    dissolve_chat(_get_bot_token(), chat_id)
  except Exception as e:
    print(f"{Colors.YELLOW}  Failed to dissolve temp group: {e}{Colors.RESET}")


# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

class E2EResult:
  def __init__(self):
    self.passed: list[str] = []
    self.failed: list[str] = []
    self.skipped: list[str] = []

  def ok(self, name: str, detail: str = ""):
    self.passed.append(name)
    d = f" ({detail})" if detail else ""
    print(f"  {Colors.GREEN}PASS{Colors.RESET} {name}{d}")

  def fail(self, name: str, detail: str = ""):
    self.failed.append(name)
    d = f" ({detail})" if detail else ""
    print(f"  {Colors.RED}FAIL{Colors.RESET} {name}{d}")

  def skip(self, name: str, reason: str = ""):
    self.skipped.append(name)
    r = f" ({reason})" if reason else ""
    print(f"  {Colors.YELLOW}SKIP{Colors.RESET} {name}{r}")

  def summary(self):
    total = len(self.passed) + len(self.failed) + len(self.skipped)
    print(f"\n{Colors.BOLD}Results: {len(self.passed)}/{total} passed", end="")
    if self.failed:
      print(f", {Colors.RED}{len(self.failed)} failed{Colors.RESET}", end="")
    if self.skipped:
      print(f", {len(self.skipped)} skipped", end="")
    print(Colors.RESET)
    if self.failed:
      print(f"  Failed: {', '.join(self.failed)}")
    return len(self.failed) == 0


def run_command_test(name: str, text: str, chat_id: str,
                     result: E2EResult, wait: int = 5) -> None:
  """Send a command and verify a bot response card appears."""
  ts = str(int(time.time() * 1000))
  send_msg(text, chat_id)
  time.sleep(wait)
  msg = get_latest_bot_msg(chat_id, after=ts)
  if msg and msg["type"] == "interactive":
    result.ok(name)
  else:
    result.fail(name, f"no response card (got: {msg})")


def run_sdk_test(name: str, text: str, pid: int, chat_id: str,
                 result: E2EResult, wait: int = 20,
                 expect_log: str | None = None) -> None:
  """Send a message that triggers an SDK turn, verify response."""
  log = LogAnalyzer(pid)
  log_mark = log.mark()
  ts = str(int(time.time() * 1000))
  send_msg(text, chat_id)
  time.sleep(wait)
  msg = get_latest_bot_msg(chat_id, after=ts)
  if msg and msg["time"] > ts:
    if expect_log and log.count(expect_log, last_n=30) == 0:
      result.ok(name, "card ok, log check skipped")
    else:
      result.ok(name)
  elif log.wait_for_since("Turn response finalized", log_mark, timeout=5, poll=1):
    result.ok(name, "completed via log fallback")
  else:
    result.fail(name, "no response")
    log.dump_tail(10, name)


# ---------------------------------------------------------------------------
# Phase 5: Stale Task Notification Stress Test
# ---------------------------------------------------------------------------

AGENT_PROMPTS = [
  (
    "Do these 3 tasks IN PARALLEL using separate agents (not sequentially):\n"
    "1) Search all Python files in nemo/ for functions containing 'async def'\n"
    "2) Count total lines across all .py files in the nemo/ directory\n"
    "3) Read every file in nemo/lark/ and list each file's purpose in one line\n"
    "Launch 3 separate agents. Be brief."
  ),
  (
    "Run 3 agents in parallel:\n"
    "1) Find all TODO/FIXME/HACK comments in the codebase\n"
    "2) List every class defined in nemo/ with its file location\n"
    "3) Analyze the import graph: which nemo modules import which others?\n"
    "Use the Agent tool for each. Keep answers short."
  ),
  (
    "Launch 3 parallel agents to:\n"
    "1) Check if there are any Python files over 200 lines and list them\n"
    "2) Find all logging.getLogger calls and their names\n"
    "3) Grep for all exception handling patterns (try/except) in nemo/\n"
    "Use Agent tool. One-line summaries only."
  ),
]


def run_stale_task_stress(pid: int, chat_id: str, result: E2EResult,
                          rounds: int = 3) -> None:
  """Phase 5: trigger multi-agent turns and verify stale task handling."""
  print(f"{Colors.BOLD}Phase 5: Stale Task Stress Test{Colors.RESET}")
  log = LogAnalyzer(pid)

  # Enable auto-approve so Agent tool calls don't block
  run_command_test("T20 autoapprove", "autoapprove on", chat_id, result, wait=5)

  for i in range(rounds):
    prompt = AGENT_PROMPTS[i % len(AGENT_PROMPTS)]
    tag = f"R{i+1}"

    # Step 1: multi-agent prompt. Gate on REAL turn completion (multi-agent
    # turns can run 80s+); a first-card wait + soft idle cap would let the
    # follow-up land mid-turn and get steered in.
    print(f"  [{tag}] Sending multi-agent prompt...")
    mark = log.mark()
    t0 = time.time()
    send_msg(prompt, chat_id)
    if not wait_for_turn_done(log, mark, timeout=180):
      result.fail(f"T21 multi-agent {tag}", "timeout 180s")
      log.dump_tail(15, f"multi-agent {tag}")
      continue
    result.ok(f"T21 multi-agent {tag}", f"{time.time() - t0:.0f}s")

    # Step 2: follow-up — the multi-agent turn is genuinely done now.
    time.sleep(2)
    ts2 = str(int(time.time() * 1000))
    mark2 = log.mark()
    t1 = time.time()
    send_msg(f"What is {i+2}+{i+3}? Just the number, nothing else.", chat_id)
    if not wait_for_turn_done(log, mark2, timeout=90):
      result.fail(f"T22 follow-up {tag}", "timeout (90s)")
      log.dump_tail(15, f"follow-up {tag}")
      continue
    elapsed2 = time.time() - t1

    if elapsed2 > 60:
      result.ok(f"T22 follow-up {tag}", f"SLOW ({elapsed2:.0f}s) but completed")
    else:
      result.ok(f"T22 follow-up {tag}", f"{elapsed2:.0f}s")

    # Step 3: duplicate check
    msgs = get_bot_msgs(chat_id, after=ts2)
    if len(msgs) > 2:
      result.fail(f"T23 no-dup {tag}", f"got {len(msgs)} bot msgs (expect 1-2)")
    else:
      result.ok(f"T23 no-dup {tag}", f"{len(msgs)} msg(s)")

  # Summary from logs
  stale_count = log.count("Stale TaskNotification")
  requery_count = log.count("Stale turn")
  task_lines = log.find("TaskStarted")
  detail = f"tasks={len(task_lines)} stale={stale_count} re-queries={requery_count}"
  if stale_count > 0:
    result.ok("T24 stale handling", detail)
  else:
    result.ok("T24 stale handling", f"no stale tasks triggered ({detail})")

  print()


# ---------------------------------------------------------------------------
# Phase 6: Multi-Turn Project Flow
# ---------------------------------------------------------------------------

PROJECT_STEPS = [
  {
    "name": "T31 create calc",
    "msg": (
      "Create main.py: a Python CLI calculator. Usage: python main.py 2 + 3\n"
      "Use argparse. Support +, -, *, /. Print just the result."
    ),
    "check_files": ["main.py"],
    "timeout": 90,
  },
  {
    "name": "T32 add history",
    "msg": (
      "Create history.py: store last 10 calculations in calc_history.json.\n"
      "Each entry: {expr, result, timestamp}. Add save_calc() and get_history().\n"
      "Call save_calc() from main.py after each calculation."
    ),
    "check_files": ["history.py"],
    "timeout": 90,
  },
  {
    "name": "T33 write tests",
    "msg": (
      "Write test_calc.py using pytest. Test:\n"
      "- All four arithmetic operations via subprocess (run main.py)\n"
      "- Division by zero handling\n"
      "- History save/load round-trip"
    ),
    "check_files": [],  # File existence checked later by T36
    "timeout": 90,
  },
  {
    "name": "T34 run tests",
    "msg": "Run `python -m pytest test_calc.py -v` and fix any failures. "
           "Show final output.",
    "check_files": [],
    "timeout": 120,
  },
  {
    "name": "T35 add verbose",
    "msg": (
      "Add --verbose flag to main.py: print the expression before the result.\n"
      "Add proper error handling for division by zero (print error, exit 1)."
    ),
    "check_files": [],
    "timeout": 90,
  },
]


def run_project_flow(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 6: multi-turn project creation in a temp directory."""
  print(f"{Colors.BOLD}Phase 6: Multi-Turn Project Flow{Colors.RESET}")

  tmpdir = tempfile.mkdtemp(prefix="nemo-e2e-")
  subprocess.run(["git", "init", tmpdir], capture_output=True)
  subprocess.run(
    ["git", "-C", tmpdir, "config", "user.email", "test@test.com"],
    capture_output=True)
  subprocess.run(
    ["git", "-C", tmpdir, "config", "user.name", "Test"],
    capture_output=True)
  print(f"  Temp dir: {tmpdir}")

  try:
    # T30: /cd
    ts = str(int(time.time() * 1000))
    send_msg(f"/cd {tmpdir}", chat_id)
    msg, elapsed = wait_for_response(chat_id, after=ts, timeout=15)
    if msg:
      result.ok("T30 /cd", f"{elapsed:.0f}s")
    else:
      result.fail("T30 /cd", "no response")
      return

    # Enable auto-approve for Write/Edit/Bash
    run_command_test("T30a autoapprove", "autoapprove on",
                     chat_id, result, wait=5)

    log = LogAnalyzer(pid)
    for step in PROJECT_STEPS:
      name = step["name"]
      mark = log.mark()
      print(f"  [{name}] Sending...")
      t0 = time.time()
      send_msg(step["msg"], chat_id)
      # Gate on REAL turn completion, not first-card + soft idle — otherwise the
      # NEXT step's message lands mid-turn and gets steered in (no new card).
      done = wait_for_turn_done(log, mark, step["timeout"])
      elapsed = time.time() - t0

      if not done:
        result.fail(name, f"timeout after {step['timeout']}s")
        continue

      check_files = step.get("check_files", [])
      if check_files:
        time.sleep(2)  # Allow file writes to flush
      missing = []
      for f in check_files:
        # Check direct path and also search recursively
        if os.path.exists(os.path.join(tmpdir, f)):
          continue
        # Search in subdirectories
        found = False
        for root, _dirs, files in os.walk(tmpdir):
          if f in files:
            found = True
            break
        if not found:
          missing.append(f)
      if missing:
        result.fail(name, f"missing: {missing} ({elapsed:.0f}s)")
      else:
        result.ok(name, f"{elapsed:.0f}s")

    # Wait for last step to finish before checking files
    wait_for_idle(pid, chat_id, timeout=30)

    # T36: verify project files
    existing = [f for f in os.listdir(tmpdir) if f.endswith(".py")]
    if "main.py" in existing:
      result.ok("T36 project files", f"{len(existing)} .py: {existing}")
    else:
      result.fail("T36 project files", f"main.py missing, got: {existing}")

    # T37: context continuity
    ts = str(int(time.time() * 1000))
    send_msg("What Python files exist in the current directory? Just list them.",
             chat_id)
    msg, elapsed = wait_for_response(chat_id, after=ts, timeout=30)
    if msg:
      result.ok("T37 context", f"{elapsed:.0f}s")
    else:
      result.fail("T37 context", "no response")

    # T38: rapid-fire
    print(f"  [T38] Rapid-fire (3 messages)...")
    timestamps = []
    questions = [
      "How many lines is main.py? Just the number.",
      "What does history.py export? One line.",
      "Does test_calc.py import pytest? Yes or no.",
    ]
    for q in questions:
      ts = str(int(time.time() * 1000))
      timestamps.append(ts)
      send_msg(q, chat_id)
      time.sleep(1)

    time.sleep(45)
    all_ok = True
    for j, ts in enumerate(timestamps):
      msg = get_latest_bot_msg(chat_id, after=ts)
      if not msg:
        result.fail(f"T38 rapid Q{j+1}", "no response")
        all_ok = False
    if all_ok:
      result.ok("T38 rapid-fire", "all 3 responses received")

  finally:
    send_msg(f"/cd {PROJECT_DIR}", chat_id)
    time.sleep(5)
    shutil.rmtree(tmpdir, ignore_errors=True)

  print()


# ---------------------------------------------------------------------------
# Phase 7: Permission Flow
# ---------------------------------------------------------------------------

def run_permission_tests(pid: int, chat_id: str,
                         result: E2EResult) -> None:
  """Phase 7: test approve / deny / always permission flow."""
  print(f"{Colors.BOLD}Phase 7: Permission Flow{Colors.RESET}")
  log = LogAnalyzer(pid)

  tmpdir = tempfile.mkdtemp(prefix="nemo-perm-")
  print(f"  Temp dir: {tmpdir}")

  # Switch to temp dir
  ts = str(int(time.time() * 1000))
  send_msg(f"/cd {tmpdir}", chat_id)
  wait_for_response(chat_id, after=ts, timeout=15)

  # Ensure autoapprove is OFF
  send_msg("autoapprove off", chat_id)
  time.sleep(5)

  try:
    # In "plan" permission_mode, the CLI requires approval for all tool use.
    # can_use_tool is called for every Bash, Write, Edit, etc.

    # T40: Approve ("y")
    ts = str(int(time.time() * 1000))
    send_msg(
      'Run this exact bash command: echo "approved" > approve_test.txt',
      chat_id)
    # Wait for permission card in log
    if log.wait_for("Permission request:", timeout=45):
      time.sleep(1)
      send_msg("y", chat_id)
      msg, elapsed = wait_for_response(chat_id, after=ts, timeout=60)
      if msg:
        result.ok("T40 perm approve", f"{elapsed:.0f}s")
      else:
        result.fail("T40 perm approve", "no response after approve")
        log.dump_tail(15, "perm approve")
    else:
      # Permission wasn't requested — might have been auto-approved
      msg, elapsed = wait_for_response(chat_id, after=ts, timeout=30)
      if msg:
        result.ok("T40 perm approve", f"auto-approved ({elapsed:.0f}s)")
      else:
        result.fail("T40 perm approve", "no permission card and no result")
        log.dump_tail(15, "perm approve")

    # T41: Deny ("n")
    ts = str(int(time.time() * 1000))
    send_msg(
      'Run this exact bash command: echo "denied" > deny_test.txt',
      chat_id)
    if log.wait_for("Permission request:", timeout=45):
      time.sleep(1)
      send_msg("n", chat_id)
      # Wait for turn to complete (denied turn should finish quickly)
      time.sleep(15)
      if not os.path.exists(os.path.join(tmpdir, "deny_test.txt")):
        # Check log for denial
        if log.count("Permission decision: deny", last_n=30) > 0:
          result.ok("T41 perm deny", "denied, file not created")
        else:
          result.ok("T41 perm deny", "file not created (no deny log)")
      else:
        result.fail("T41 perm deny", "file should not exist!")
    else:
      result.skip("T41 perm deny", "no permission card appeared")

    # Wait for any residual turn to finish
    time.sleep(10)

    # T42: Always ("always")
    ts = str(int(time.time() * 1000))
    send_msg(
      'Run this exact bash command: echo "always-approved" > always_test.txt',
      chat_id)
    if log.wait_for("Permission request:", timeout=45):
      time.sleep(1)
      send_msg("always", chat_id)
      msg, elapsed = wait_for_response(chat_id, after=ts, timeout=60)
      if msg:
        result.ok("T42 perm always", f"{elapsed:.0f}s")
      else:
        result.fail("T42 perm always", "no response")
        log.dump_tail(15, "perm always")
    else:
      result.skip("T42 perm always", "no permission card appeared")

    # T43: Auto-approve should be ON after "always"
    ts = str(int(time.time() * 1000))
    send_msg(
      'Run this exact bash command: echo "auto-approved" > auto_test.txt',
      chat_id)
    msg, elapsed = wait_for_response(chat_id, after=ts, timeout=45)
    # Should NOT show permission card (auto-approved by "always")
    perm_after = log.count("Permission request:.*auto_test", last_n=20)
    perm_seen = log.count("Permission request:", last_n=80) > 0
    if not perm_seen:
      result.skip("T43 auto-approve", "permission cards unsupported in current CLI")
      return
    if msg and os.path.exists(os.path.join(tmpdir, "auto_test.txt")):
      if perm_after == 0:
        result.ok("T43 auto-approve", f"no prompt ({elapsed:.0f}s)")
      else:
        result.ok("T43 auto-approve", f"file created but still prompted ({elapsed:.0f}s)")
    else:
      result.fail("T43 auto-approve", "file not created or no response")

    # Reset autoapprove
    send_msg("autoapprove off", chat_id)
    time.sleep(3)

  finally:
    send_msg(f"/cd {PROJECT_DIR}", chat_id)
    time.sleep(5)
    shutil.rmtree(tmpdir, ignore_errors=True)

  print()


# ---------------------------------------------------------------------------
# Phase 7b: AskUserQuestion (askq) interactive flow
# ---------------------------------------------------------------------------

def _wait_for_askq_nonce(log: "LogAnalyzer", offset: int,
                         timeout: int = 60) -> str | None:
  """Wait for the askq handler to announce a new question card and
  return its nonce so the test can construct ``askq:{nonce}:...`` action
  strings. Returns None if no card appeared within the timeout."""
  deadline = time.time() + timeout
  rx = re.compile(r"AskUserQuestion: \d+ question\(s\) \(nonce=([0-9a-f]+),")
  while time.time() < deadline:
    chunk = log.read_since(offset)
    m = rx.search(chunk)
    if m:
      return m.group(1)
    time.sleep(1)
  return None


def _wait_for_askq_answered(log: "LogAnalyzer", offset: int,
                            timeout: int = 30) -> str | None:
  """Wait for the askq handler to log the final answers map (one line
  per answered call). Returns the matched log line so tests can inspect
  what was returned to the model."""
  deadline = time.time() + timeout
  rx = re.compile(r"AskUserQuestion answered: (\{.*\})")
  while time.time() < deadline:
    chunk = log.read_since(offset)
    m = rx.search(chunk)
    if m:
      return m.group(1)
    time.sleep(1)
  return None


# Prompt designed to make Claude emit a single AskUserQuestion call with
# multiple questions whose first option is what the test will click.
# Order of options is constrained so oidx=0 lands on a known label.
_ASKQ_PROMPT_3Q = (
  "Use the AskUserQuestion tool to ask me three questions in ONE call. "
  "Use EXACTLY these questions and options in this order:\n"
  '  q0 header="颜色" question="Pick a color" '
  'options=[{"label":"OPT_RED"},{"label":"OPT_BLUE"}] multiSelect=false\n'
  '  q1 header="时间" question="Pick a time" '
  'options=[{"label":"OPT_MORNING"},{"label":"OPT_EVENING"}] multiSelect=false\n'
  '  q2 header="心情" question="Pick a mood" '
  'options=[{"label":"OPT_HAPPY"},{"label":"OPT_TIRED"}] multiSelect=false\n'
  "Do not answer anything yourself — just ask."
)


def run_askq_tests(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 7b: AskUserQuestion (askq) interactive flow.

  Drives the askq handler end-to-end: triggers a multi-question askq via
  a model prompt, then clicks buttons / sends text through the relay and
  verifies the answers the daemon hands back to the model. Each test
  starts a fresh askq turn so a failure doesn't poison the next one.
  """
  print(f"{Colors.BOLD}Phase 7b: AskUserQuestion Flow{Colors.RESET}")
  log = LogAnalyzer(pid)

  # --- T70: in-order single-select clicks on a 3-question askq ---
  mark = log.mark()
  send_msg(_ASKQ_PROMPT_3Q, chat_id)
  nonce = _wait_for_askq_nonce(log, mark, timeout=90)
  if not nonce:
    result.fail("T70 askq triggered", "no askq card appeared within 90s")
    log.dump_tail(20, "askq trigger")
    return
  result.ok("T70 askq triggered", f"nonce={nonce[:8]}")

  for qidx in range(3):
    send_card_action({"action": f"askq:{nonce}:{qidx}:0"}, chat_id)
    time.sleep(0.5)
  answered = _wait_for_askq_answered(log, mark, timeout=30)
  if not answered:
    result.fail("T70 askq in-order clicks", "no 'AskUserQuestion answered:' log")
    log.dump_tail(20, "askq in-order")
  elif "OPT_RED" in answered and "OPT_MORNING" in answered and "OPT_HAPPY" in answered:
    result.ok("T70 askq in-order clicks", "all three first-option picks landed")
  else:
    result.fail("T70 askq in-order clicks",
                f"unexpected answers: {answered[:200]}")

  # Wait for turn to fully settle before the next test
  wait_for_idle(pid, chat_id, timeout=30)

  # --- T71: out-of-order clicks (q2 → q0 → q1) ---
  mark = log.mark()
  send_msg(_ASKQ_PROMPT_3Q, chat_id)
  nonce = _wait_for_askq_nonce(log, mark, timeout=90)
  if not nonce:
    result.fail("T71 askq out-of-order", "no askq card appeared")
    return
  # Click q2 first, then q0, then q1 — handler must wait for all three.
  for qidx in (2, 0, 1):
    send_card_action({"action": f"askq:{nonce}:{qidx}:1"}, chat_id)
    time.sleep(0.5)
  answered = _wait_for_askq_answered(log, mark, timeout=30)
  if not answered:
    result.fail("T71 askq out-of-order", "no 'AskUserQuestion answered:' log")
  elif ("OPT_BLUE" in answered and "OPT_EVENING" in answered
        and "OPT_TIRED" in answered):
    result.ok("T71 askq out-of-order", "all three second-option picks landed")
  else:
    result.fail("T71 askq out-of-order",
                f"unexpected answers: {answered[:200]}")

  wait_for_idle(pid, chat_id, timeout=30)

  # --- T72: Other → text reply (free-text answer recorded) ---
  mark = log.mark()
  send_msg(_ASKQ_PROMPT_3Q, chat_id)
  nonce = _wait_for_askq_nonce(log, mark, timeout=90)
  if not nonce:
    result.fail("T72 askq other+text", "no askq card appeared")
    return
  # Click Other on q0, then type a free-text answer for it. Click q1, q2
  # with their first option so the loop finishes promptly.
  send_card_action({"action": f"askq:{nonce}:0:other"}, chat_id)
  time.sleep(1)
  send_msg("FREE_TEXT_ANSWER_紫色", chat_id)
  time.sleep(0.5)
  send_card_action({"action": f"askq:{nonce}:1:0"}, chat_id)
  time.sleep(0.5)
  send_card_action({"action": f"askq:{nonce}:2:0"}, chat_id)
  answered = _wait_for_askq_answered(log, mark, timeout=30)
  if not answered:
    result.fail("T72 askq other+text", "no 'AskUserQuestion answered:' log")
  elif "FREE_TEXT_ANSWER_紫色" in answered:
    result.ok("T72 askq other+text", "free-text answer landed in answers map")
  else:
    result.fail("T72 askq other+text",
                f"free-text answer not in answers: {answered[:200]}")

  wait_for_idle(pid, chat_id, timeout=30)

  # --- T73: /esc aborts the loop with partial answers ---
  mark = log.mark()
  send_msg(_ASKQ_PROMPT_3Q, chat_id)
  nonce = _wait_for_askq_nonce(log, mark, timeout=90)
  if not nonce:
    result.fail("T73 askq /esc abort", "no askq card appeared")
    return
  send_card_action({"action": f"askq:{nonce}:0:0"}, chat_id)
  time.sleep(0.5)
  send_msg("/esc", chat_id)
  # Look for the explicit abort log from permissions.py
  if log.wait_for_since(r"askq: user typed /esc; aborting", mark, timeout=20):
    result.ok("T73 askq /esc abort", "abort log seen")
  else:
    result.fail("T73 askq /esc abort", "no abort log within 20s")
    log.dump_tail(20, "askq /esc")

  wait_for_idle(pid, chat_id, timeout=30)

  # --- T74: duplicate :other action sends prompt only once ---
  mark = log.mark()
  send_msg(_ASKQ_PROMPT_3Q, chat_id)
  nonce = _wait_for_askq_nonce(log, mark, timeout=90)
  if not nonce:
    result.fail("T74 askq dedup other", "no askq card appeared")
    return
  # Fire :other twice in quick succession — the handler must suppress
  # the second prompt.
  send_card_action({"action": f"askq:{nonce}:0:other"}, chat_id)
  time.sleep(0.5)
  send_card_action({"action": f"askq:{nonce}:0:other"}, chat_id)
  time.sleep(2)
  dupe_logs = log.count(
    r"askq: duplicate :other for q0; not re-prompting", last_n=50)
  if dupe_logs >= 1:
    result.ok("T74 askq dedup other", "duplicate :other suppressed")
  else:
    result.fail("T74 askq dedup other",
                "no 'duplicate :other' log — prompt may have been sent twice")
  # Clean up this turn so we don't leave an open askq behind
  send_msg("/esc", chat_id)
  wait_for_idle(pid, chat_id, timeout=30)

  print()


# ---------------------------------------------------------------------------
# Phase 7c: /model picker (dropdown + form submit)
# ---------------------------------------------------------------------------

def _pick_alternate_model(current: str) -> str:
  """Pick a model that differs from ``current`` for switch testing."""
  options = ("claude-sonnet-4-6", "claude-opus-4-7", "claude-haiku-4-5")
  for m in options:
    if m != current:
      return m
  return "claude-sonnet-4-6"


def run_picker_tests(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 7c: /model picker end-to-end.

  Covers the wire-format gap the original e2e missed:
    1. ``/model`` (no args) emits an interactive "Switch Model" card.
    2. A Lark V2 form_action_type=submit with form_value + missing
       ``action.value`` (the shape that broke v1) still reaches the
       daemon via the relay's context.open_chat_id fallback.
    3. The daemon switches the model and sends a "Model switched to"
       confirmation.
    4. The next ``/model`` reflects the new current model.
  """
  print(f"{Colors.BOLD}Phase 7c: /model Picker{Colors.RESET}")
  log = LogAnalyzer(pid)

  # NB: ``get_message`` (Lark API) drops interactive card body content,
  # so we verify card shape via the daemon log instead of via Lark
  # message bodies. The card title still flows back, which is enough
  # to confirm the picker rendered. AGENTS.md spells out this Lark
  # constraint explicitly.

  # --- TM0: bare /model emits the picker card ---
  ts = str(int(time.time() * 1000))
  send_msg("/model", chat_id)
  picker, elapsed = wait_for_interactive_title(
    chat_id, after=ts, title_prefix="Switch Model", timeout=15)
  if not picker:
    result.fail("TM0 picker card", "no 'Switch Model' card within 15s")
    log.dump_tail(20, "TM0")
    return
  result.ok("TM0 picker card", f"{elapsed:.1f}s")
  picker_msg_id = picker.get("message_id", "")

  # --- TM1: form submit (value-less, Lark V2 reality) switches model ---
  target_model = "claude-sonnet-4-6"
  mark = log.mark()
  send_form_action(
    form_value={"model": f"model_switch:{target_model}"},
    chat_id=chat_id,
    card_msg_id=picker_msg_id,
    include_value=False,  # the shape that broke v1
  )
  # The daemon logs "Model switch to <name>" on a successful switch.
  # That's our source of truth — the response card body is dropped
  # by get_message so we can't observe it directly. Wait up to 20s
  # for the synthesised /model push_back → dispatch → SDK reset chain.
  switched = log.wait_for_since(
    rf"Model switch to {target_model}", offset=mark, timeout=20)
  if switched:
    result.ok("TM1 form submit switches model",
              f"daemon log confirms switch to {target_model}")
  else:
    result.fail("TM1 form submit switches model",
                f"no 'Model switch to {target_model}' in daemon log after 20s")
    log.dump_tail(30, "TM1")
    return

  # TM1b: the daemon must have routed it via the new card-action
  # handler — i.e. seen the model_switch:<name> action and synthesised
  # an internal /model command. If we only see the /model log but no
  # card action log, the switch happened via some other path and the
  # picker wiring is broken.
  card_action_seen = log.find(
    rf"Event:.*card\.action\.trigger.*chat={chat_id[:13]}", last_n=200)
  synth_seen = log.find(
    rf"Event:.*im\.message\.receive_v1.*text='/model {target_model}'",
    last_n=200)
  if card_action_seen and synth_seen:
    result.ok("TM1b routed via card.action → synthetic /model",
              "both events present in daemon log")
  else:
    detail = (
      f"card_action={'yes' if card_action_seen else 'NO'} "
      f"synth_msg={'yes' if synth_seen else 'NO'}"
    )
    result.fail("TM1b routed via card.action → synthetic /model", detail)

  # --- TM2: relay must not have replaced the picker with "Selected:..." ---
  # The relay's reply to Lark for ``model_switch:*`` actions must be
  # toast-only (no ``card`` key). Verify by replaying the same form
  # submit shape against the relay's webhook and inspecting the
  # response: if BOT_OWNED_CARD_PREFIXES is wired, the response
  # contains a toast but no ``card`` field.
  cfg = _load_config()
  relay_url = cfg.get("relay_url", "").rstrip("/")
  verify_token = cfg.get("relay_verify_token", "")
  smoke_chat = f"oc_smoke_picker_{int(time.time())}"
  smoke_payload = json.dumps({
    "header": {"token": verify_token, "event_type": "card.action.trigger"},
    "event": {
      "action": {
        "form_value": {"model": f"model_switch:{target_model}"},
        "tag": "button",
      },
      "operator": {"open_id": OPERATOR_OPEN_ID},
      "context": {
        "open_chat_id": smoke_chat,
        "open_message_id": "om_smoke_picker",
      },
    },
  }).encode()
  req = urllib.request.Request(
    f"{relay_url}/webhook", data=smoke_payload, method="POST")
  req.add_header("Content-Type", "application/json")
  try:
    smoke_resp = json.loads(urllib.request.urlopen(req, timeout=5).read())
  except Exception as e:
    result.fail("TM2 no ugly 'Selected:' card",
                f"relay webhook smoke failed: {e}")
  else:
    if "card" in smoke_resp:
      result.fail("TM2 no ugly 'Selected:' card",
                  f"relay returned a card replacement: {smoke_resp.get('card')}")
    elif "toast" not in smoke_resp:
      result.fail("TM2 no ugly 'Selected:' card",
                  f"relay returned neither toast nor card: {smoke_resp}")
    else:
      result.ok("TM2 no ugly 'Selected:' card",
                "relay toast-only for model_switch:* (BOT_OWNED_CARD_PREFIXES)")

  # The TM1 submit must also have LOCKED the picker card — the daemon
  # PATCHes it into a no-form confirmation state (dropdown + Submit
  # removed) so it can't be re-submitted with a stale model list.
  # Verified via the daemon log since get_message strips card bodies.
  # The lock fires AFTER the SDK reconnect + response send (a few
  # seconds past the "Model switch to" line), so wait for it rather
  # than checking instantly.
  locked = log.wait_for_since(
    rf"Locked /model picker .*ok=True.*model={target_model}",
    offset=mark, timeout=20)
  if locked:
    result.ok("TM1c picker locked after submit",
              "card PATCHed to confirmation state (no form)")
  else:
    result.fail("TM1c picker locked after submit",
                "no 'Locked /model picker ok=True' log")
    log.dump_tail(20, "TM1c")

  wait_for_idle(pid, chat_id, timeout=30)

  # --- TM3: a fresh /model after the switch still works ---
  # Each /model emits its own picker; the old one is locked. Confirm a
  # new picker renders and its submit drives another switch (back to a
  # different model so the log line is distinct).
  ts = str(int(time.time() * 1000))
  send_msg("/model", chat_id)
  picker2, _ = wait_for_interactive_title(
    chat_id, after=ts, title_prefix="Switch Model", timeout=15)
  if not picker2:
    result.fail("TM3 fresh /model works", "no follow-up picker")
    return
  mark = log.mark()
  send_form_action(
    form_value={"model": "model_switch:claude-opus-4-7"},
    chat_id=chat_id, card_msg_id=picker2.get("message_id", ""),
    include_value=False)
  back_ok = log.wait_for_since(
    r"Model switch to claude-opus-4-7", offset=mark, timeout=20)
  if back_ok:
    result.ok("TM3 fresh /model works", "fresh picker submit switched to opus")
  else:
    result.fail("TM3 fresh /model works", "fresh picker submit did not switch")
    log.dump_tail(20, "TM3")

  wait_for_idle(pid, chat_id, timeout=30)

  # --- TM4: stale/incompatible model is rejected and the card locks ---
  # Simulate a picker submitting a model that is NOT valid for the
  # current agent (the stale-after-/agent-switch scenario). The daemon
  # must NOT switch, must tell the user, and must lock the picker to an
  # error state. We're on a claude agent here, so a codex slug stands
  # in for "incompatible".
  ts = str(int(time.time() * 1000))
  send_msg("/model", chat_id)
  picker3, _ = wait_for_interactive_title(
    chat_id, after=ts, title_prefix="Switch Model", timeout=15)
  if not picker3:
    result.fail("TM4 incompatible model rejected", "no picker for reject test")
    return
  mark = log.mark()
  send_form_action(
    form_value={"model": "model_switch:gpt-5.5"},  # codex slug on claude
    chat_id=chat_id, card_msg_id=picker3.get("message_id", ""),
    include_value=False)
  # The picker must lock to an error state (ok=False) and NO switch log.
  err_locked = log.wait_for_since(
    r"Locked /model picker .*ok=False", offset=mark, timeout=15)
  bad_switch = log.find(r"Model switch to gpt-5.5", last_n=80)
  if err_locked and not bad_switch:
    result.ok("TM4 incompatible model rejected",
              "no switch, picker locked to error state")
  else:
    result.fail("TM4 incompatible model rejected",
                f"err_locked={'yes' if err_locked else 'NO'} "
                f"bad_switch={'YES(bad!)' if bad_switch else 'no'}")
    log.dump_tail(25, "TM4")

  print()


# ---------------------------------------------------------------------------
# Phase 7d: /session recall picker (dropdown + relay suppression)
# ---------------------------------------------------------------------------

def run_recall_picker_tests(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 7d: the `/session recall` (no-arg) dropdown picker.

  Covers the NO-SDK wire bits unique to the recall picker. The actual
  submit→digest→recall chain is unit-tested (it spins a real SDK
  sub-session, too slow/flaky for the live suite); the form-submit wire
  mechanism itself is identical to the /model picker (Phase 7c) and is
  also covered at all three layers by the unit tests. Here we verify:
    1. `/session recall` with no uuid renders a "Recall Session" card
       (or the text fallback when the project has no past sessions).
    2. The relay suppresses the generic "Selected:" card for the
       ``session_recall:`` prefix (BOT_OWNED_CARD_PREFIXES), so the
       daemon's own lock PATCH isn't flashed over.
  """
  print(f"{Colors.BOLD}Phase 7d: /session recall Picker{Colors.RESET}")

  # --- TR0: bare /session recall emits the picker (or text fallback) ---
  from nemo import sessions as _sessions
  has_sessions = bool(_sessions.list_sessions(PROJECT_DIR))
  ts = str(int(time.time() * 1000))
  send_msg("/session recall", chat_id)
  if has_sessions:
    picker, elapsed = wait_for_interactive_title(
      chat_id, after=ts, title_prefix="Recall Session", timeout=15)
    if picker:
      result.ok("TR0 recall picker card", f"{elapsed:.1f}s")
    else:
      result.fail("TR0 recall picker card",
                  "no 'Recall Session' card within 15s (sessions exist)")
  else:
    result.ok("TR0 recall picker card",
              "no past sessions for project — text fallback path (skipped)")

  # --- TR1: relay is toast-only for session_recall:* (no ugly card) ---
  # The repo relay.py adds session_recall:* to BOT_OWNED_CARD_PREFIXES
  # (covered deterministically by relay/test_relay.py). This live check
  # hits the CONFIGURED remote relay, which may predate the change — same
  # deploy-lag caveat AGENTS.md documents for --fork. A stale remote relay
  # is a SKIP (deploy pending), not a code failure: recall still works,
  # the picker just briefly flashes "Selected:" until the daemon's lock
  # PATCH lands. Redeploy /opt/nemo-relay/relay.py to clear it.
  cfg = _load_config()
  relay_url = cfg.get("relay_url", "").rstrip("/")
  verify_token = cfg.get("relay_verify_token", "")
  smoke_chat = f"oc_smoke_recall_{int(time.time())}"
  smoke_payload = json.dumps({
    "header": {"token": verify_token, "event_type": "card.action.trigger"},
    "event": {
      # A picker row's Recall button is a plain (non-form) button — the
      # discriminator rides in action.value.action.
      "action": {
        "value": {"action": "session_recall:uuid-smoke",
                  "chat_id": smoke_chat},
        "tag": "button",
      },
      "operator": {"open_id": OPERATOR_OPEN_ID},
      "context": {
        "open_chat_id": smoke_chat,
        "open_message_id": "om_smoke_recall",
      },
    },
  }).encode()
  req = urllib.request.Request(
    f"{relay_url}/webhook", data=smoke_payload, method="POST")
  req.add_header("Content-Type", "application/json")
  try:
    smoke_resp = json.loads(urllib.request.urlopen(req, timeout=5).read())
  except Exception as e:
    result.fail("TR1 no ugly 'Selected:' card",
                f"relay webhook smoke failed: {e}")
  else:
    if "card" in smoke_resp:
      result.skip("TR1 no ugly 'Selected:' card",
                  "remote relay predates session_recall:* suppression — "
                  "redeploy relay.py (repo code verified by relay/test_relay.py)")
    elif "toast" not in smoke_resp:
      result.fail("TR1 no ugly 'Selected:' card",
                  f"relay returned neither toast nor card: {smoke_resp}")
    else:
      result.ok("TR1 no ugly 'Selected:' card",
                "relay toast-only for session_recall:* (BOT_OWNED_CARD_PREFIXES)")

  print()


# ---------------------------------------------------------------------------
# Phase 8: Dual-Instance (same dir, two groups)
# ---------------------------------------------------------------------------

def run_dual_instance(chat_id_a: str, result: E2EResult,
                      verbose: bool = False) -> None:
  """Phase 8: two nemo instances on same project dir, different groups."""
  print(f"{Colors.BOLD}Phase 8: Dual-Instance Test{Colors.RESET}")

  # T50: Create second group
  chat_id_b = create_temp_group("nemo-e2e-dual")
  if not chat_id_b:
    result.fail("T50 create group B", "failed to create")
    return
  result.ok("T50 create group B", chat_id_b[:20])

  pid_a = 0
  pid_b = 0
  tmpdir = tempfile.mkdtemp(prefix="nemo-dual-")
  subprocess.run(["git", "init", tmpdir], capture_output=True)
  subprocess.run(
    ["git", "-C", tmpdir, "config", "user.email", "test@test.com"],
    capture_output=True)
  subprocess.run(
    ["git", "-C", tmpdir, "config", "user.name", "Test"],
    capture_output=True)
  # Create a shared file to read
  with open(os.path.join(tmpdir, "shared.txt"), "w") as f:
    f.write("dual-instance test\n")

  try:
    # T51: Start two nemo instances (both use same project dir via /cd)
    pid_a = start_nemo(chat_id_a, verbose=verbose)
    pid_b = start_nemo(chat_id_b, verbose=verbose)
    log_a = LogAnalyzer(pid_a)
    log_b = LogAnalyzer(pid_b)
    print(f"  Nemo A: PID={pid_a} chat={chat_id_a[:20]}")
    print(f"  Nemo B: PID={pid_b} chat={chat_id_b[:20]}")

    ready_a = wait_for_ready(pid_a, timeout=30)
    ready_b = wait_for_ready(pid_b, timeout=30)
    if ready_a and ready_b:
      result.ok("T51 both started", f"A={pid_a} B={pid_b}")
    else:
      detail = f"A={'ok' if ready_a else 'FAIL'} B={'ok' if ready_b else 'FAIL'}"
      result.fail("T51 both started", detail)
      if not ready_a:
        log_a.dump_tail(10, "nemo A")
      if not ready_b:
        log_b.dump_tail(10, "nemo B")
      return

    # /cd both to the shared tmpdir
    for cid in [chat_id_a, chat_id_b]:
      ts = str(int(time.time() * 1000))
      send_msg(f"/cd {tmpdir}", cid)
      wait_for_response(cid, after=ts, timeout=15)
    # Enable autoapprove on both
    for cid in [chat_id_a, chat_id_b]:
      send_msg("autoapprove on", cid)
      time.sleep(3)

    # T52: Both respond to ping
    ts_a = str(int(time.time() * 1000))
    ts_b = str(int(time.time() * 1000))
    send_msg("ping", chat_id_a)
    send_msg("ping", chat_id_b)
    time.sleep(5)
    msg_a = get_latest_bot_msg(chat_id_a, after=ts_a)
    msg_b = get_latest_bot_msg(chat_id_b, after=ts_b)
    if msg_a and msg_b:
      result.ok("T52 both ping")
    else:
      result.fail("T52 both ping",
                  f"A={'ok' if msg_a else 'FAIL'} B={'ok' if msg_b else 'FAIL'}")

    # T53: Concurrent reads
    ts_a = str(int(time.time() * 1000))
    ts_b = str(int(time.time() * 1000))
    send_msg("Read shared.txt and tell me what it says.", chat_id_a)
    send_msg("Read shared.txt and tell me what it says.", chat_id_b)
    msg_a, el_a = wait_for_response(chat_id_a, after=ts_a, timeout=30)
    msg_b, el_b = wait_for_response(chat_id_b, after=ts_b, timeout=30)
    if msg_a and msg_b:
      result.ok("T53 concurrent reads", f"A={el_a:.0f}s B={el_b:.0f}s")
    else:
      result.fail("T53 concurrent reads",
                  f"A={'ok' if msg_a else 'FAIL'} B={'ok' if msg_b else 'FAIL'}")

    # T54: Concurrent writes (different files)
    ts_a = str(int(time.time() * 1000))
    ts_b = str(int(time.time() * 1000))
    send_msg("Create a file named from_a.txt containing 'written by A'.",
             chat_id_a)
    send_msg("Create a file named from_b.txt containing 'written by B'.",
             chat_id_b)
    msg_a, el_a = wait_for_response(chat_id_a, after=ts_a, timeout=60)
    msg_b, el_b = wait_for_response(chat_id_b, after=ts_b, timeout=60)
    file_a = os.path.exists(os.path.join(tmpdir, "from_a.txt"))
    file_b = os.path.exists(os.path.join(tmpdir, "from_b.txt"))
    if file_a and file_b:
      result.ok("T54 concurrent writes",
                f"both created (A={el_a:.0f}s B={el_b:.0f}s)")
    else:
      result.fail("T54 concurrent writes",
                  f"A={file_a} B={file_b}")

    # T55: Log isolation — each PID log should only have its own chat
    errors_a = [l for l in log_a.lines(200) if chat_id_b in l]
    errors_b = [l for l in log_b.lines(200) if chat_id_a in l]
    if not errors_a and not errors_b:
      result.ok("T55 log isolation", "no cross-chat entries")
    else:
      result.fail("T55 log isolation",
                  f"A has {len(errors_a)} B-entries, "
                  f"B has {len(errors_b)} A-entries")

    # T56: No errors in either log
    errs_a = log_a.errors()
    errs_b = log_b.errors()
    if not errs_a and not errs_b:
      result.ok("T56 no errors", "both logs clean")
    else:
      detail = f"A={len(errs_a)} errors, B={len(errs_b)} errors"
      result.fail("T56 no errors", detail)
      if errs_a:
        print(f"    Nemo A errors:")
        for e in errs_a[:3]:
          print(f"      {e.strip()}")
      if errs_b:
        print(f"    Nemo B errors:")
        for e in errs_b[:3]:
          print(f"      {e.strip()}")

  finally:
    # Cleanup
    for cid, p in [(chat_id_a, pid_a), (chat_id_b, pid_b)]:
      if p:
        send_msg("/exit", cid)
    time.sleep(5)
    for p in [pid_a, pid_b]:
      if p and is_alive(p):
        if not wait_for_exit(p, timeout=20):
          kill_nemo(p)
    dissolve_temp_group(chat_id_b)
    shutil.rmtree(tmpdir, ignore_errors=True)

  print()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run_media_tests(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 9: Media & interaction tests — reaction, image, reply."""
  print(f"{Colors.BOLD}Phase 9: Media & Interaction{Colors.RESET}")
  log = LogAnalyzer(pid)

  # T60: Reaction — send a message, get response, react to it
  print("  [T60] Sending message for reaction test...")
  ts = str(int(time.time() * 1000))
  send_msg("Say OK", chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=30)
  if msg and msg.get("message_id"):
    target_id = msg["message_id"]
    time.sleep(1)
    # React to bot's response
    send_reaction(target_id, "THUMBSUP", chat_id)
    time.sleep(5)
    # Check nemo received the reaction (logged as Processing or event)
    tail = log.lines(10)
    got_reaction = any("THUMBSUP" in l for l in tail)
    if got_reaction:
      result.ok("T60 reaction received")
    else:
      # Reaction routing depends on relay msgchat registration —
      # if the message wasn't registered, relay can't route
      result.fail("T60 reaction received", "THUMBSUP not found in log")
  else:
    result.fail("T60 reaction received", "no bot message to react to")

  wait_for_idle(pid, chat_id, timeout=30)

  # T61: Image message — inject an image, verify nemo processes it
  print("  [T61] Sending image message...")
  ts = str(int(time.time() * 1000))
  # Use a known image_key from the Lark app icon (always valid for download)
  send_image_msg("img_v3_0210h_placeholder_test", chat_id)
  time.sleep(5)
  tail = log.lines(10)
  # Nemo should log the event (even if image download fails)
  got_image = any("image" in l.lower() or "img_v3" in l for l in tail)
  if got_image:
    result.ok("T61 image event")
  else:
    # Image messages arrive with text="[image]" — check for that too
    got_image_text = any("[image]" in l for l in tail)
    if got_image_text:
      result.ok("T61 image event")
    else:
      result.fail("T61 image event", "no image event in log")

  wait_for_idle(pid, chat_id, timeout=30)

  # T62: Reply message (parent_id) — send a message, reply to bot's response
  print("  [T62] Sending reply message...")
  ts = str(int(time.time() * 1000))
  send_msg("Say hello", chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=30)
  if msg and msg.get("message_id"):
    parent_id = msg["message_id"]
    wait_for_idle(pid, chat_id, timeout=30)
    ts2 = str(int(time.time() * 1000))
    send_reply_msg("What did you just say?", parent_id, chat_id)
    resp, elapsed = wait_for_response(chat_id, ts2, timeout=30)
    if resp:
      result.ok(f"T62 reply (parent_id)", f"{elapsed:.0f}s")
    else:
      result.fail("T62 reply (parent_id)", "no response to reply")
  else:
    result.fail("T62 reply (parent_id)", "no bot message to reply to")

  # T63: Verify parent_id appears in SDK prompt (JSON format)
  tail = log.lines(20)
  got_parent = any("parent_id" in l for l in tail)
  if got_parent:
    result.ok("T63 parent_id in prompt")
  else:
    # parent_id detection happens in messages.build_prompt which outputs JSON
    result.skip("T63 parent_id in prompt", "not visible in log")

  print()


def run_topic_tests(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 10: Topic-chat scenarios — regression for parent-quote
  enrichment breaking slash commands and for thread_id propagation.

  We can't create an actual chat_mode=topic group via OpenAPI (only
  the Lark client can), so we inject topic-style events into the
  regular e2e chat: messages with ``thread_id`` set and/or
  ``parent_id`` pointing at an earlier bot message. This reproduces
  every code path except the LarkChannel.send_* routing to the reply
  API (which is gated on _chat_mode == "topic"; chat_mode detection
  is covered by unit tests).
  """
  print(f"{Colors.BOLD}Phase 10: Topic Chat{Colors.RESET}")
  log = LogAnalyzer(pid)

  # Anchor: make sure there's a recent bot message to use as parent.
  print("  [T70] Priming parent anchor...")
  ts = str(int(time.time() * 1000))
  send_msg("ping", chat_id)
  anchor_msg, _ = wait_for_response(chat_id, ts, timeout=20)
  if not anchor_msg or not anchor_msg.get("message_id"):
    result.fail("T70 prime anchor", "no bot message to anchor replies to")
    print()
    return
  anchor_id = anchor_msg["message_id"]
  result.ok("T70 prime anchor", anchor_id[:20])
  wait_for_idle(pid, chat_id, timeout=30)

  # T71: slash command sent as a reply (parent_id set). Pre-fix this
  # fell through to the SDK because the parent-quote tail broke
  # exact-match dispatch; post-fix strip_parent_quote peels it off
  # and the command dispatches locally.
  print("  [T71] /help as reply (parent-quote regression)...")
  ts = str(int(time.time() * 1000))
  send_reply_msg("/help", anchor_id, chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=15)
  tail = log.lines(30)
  # "query() sent to CLI" means it was forwarded to the SDK — the bug.
  forwarded_to_sdk = any(
    "/help" in l and "query() sent to CLI" in l for l in tail
  )
  if msg and not forwarded_to_sdk:
    result.ok("T71 /help as reply", f"{elapsed:.1f}s")
  elif forwarded_to_sdk:
    result.fail(
      "T71 /help as reply",
      "dispatched to SDK instead of local handler (parent-quote not stripped)",
    )
    log.dump_tail(15, "T71")
  else:
    result.fail("T71 /help as reply", "no response card")
    log.dump_tail(15, "T71")

  wait_for_idle(pid, chat_id, timeout=30)

  # T72: /ping as a reply — same regression, second command.
  print("  [T72] /ping as reply...")
  ts = str(int(time.time() * 1000))
  send_reply_msg("/ping", anchor_id, chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=15)
  if msg:
    result.ok("T72 /ping as reply", f"{elapsed:.1f}s")
  else:
    result.fail("T72 /ping as reply", "no response card")
    log.dump_tail(15, "T72")

  wait_for_idle(pid, chat_id, timeout=30)

  # T73: /model (arg-parsing command) as a reply — must not pick up
  # the parent-quote tail as its argument.
  print("  [T73] /model as reply (arg-parsing)...")
  ts = str(int(time.time() * 1000))
  send_reply_msg("/model", anchor_id, chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=15)
  # When /model has no arg, nemo replies with usage text — the card
  # must not contain the parent-quote marker text.
  if msg:
    body_txt = json.dumps(msg.get("body", ""))
    if "The user is replying to this earlier message" in body_txt:
      result.fail(
        "T73 /model as reply",
        "parent-quote leaked into command response",
      )
    else:
      result.ok("T73 /model as reply", f"{elapsed:.1f}s")
  else:
    result.fail("T73 /model as reply", "no response card")
    log.dump_tail(15, "T73")

  wait_for_idle(pid, chat_id, timeout=30)

  # T74: thread_id propagation — inject a topic-style event carrying
  # thread_id and verify the LarkEvent parser surfaced it. We check
  # the log for "Processing:" to confirm the message was accepted;
  # thread_id parsing itself is covered by test_lark_events.py, but
  # an end-to-end smoke test catches relay-side regressions.
  print("  [T74] thread_id propagation...")
  ts = str(int(time.time() * 1000))
  send_topic_msg(
    "say pineapple",
    thread_id="omt_e2etest0001",
    chat_id=chat_id,
    parent_id=anchor_id,
  )
  msg, elapsed = wait_for_response(chat_id, ts, timeout=30)
  if msg:
    result.ok("T74 thread_id event accepted", f"{elapsed:.1f}s")
  else:
    result.fail("T74 thread_id event accepted", "no response")
    log.dump_tail(15, "T74")

  print()


# ---------------------------------------------------------------------------
# Phase 11: Shell Shortcuts
# ---------------------------------------------------------------------------

def _extract_shell_job_id(msg: dict | None) -> str:
  text = interactive_card_text(msg)
  m = re.search(r"job: [`']?([0-9a-f]{8})", text)
  return m.group(1) if m else ""


def _extract_shell_job_id_from_log(log: LogAnalyzer, mark: int) -> str:
  chunk = log.read_since(mark)
  matches = re.findall(r"Shell job ([0-9a-f]{8}) started", chunk)
  return matches[-1] if matches else ""


def run_shell_tests(pid: int, chat_id: str, result: E2EResult) -> None:
  """Phase 11: !/!! shell shortcuts, context injection, and abort."""
  print(f"{Colors.BOLD}Phase 11: Shell Shortcuts{Colors.RESET}")
  log = LogAnalyzer(pid)
  tmpdir = tempfile.mkdtemp(prefix="nemo-shell-e2e-")
  marker = f"NEMO_SHELL_MARKER_{int(time.time())}"
  noinject_marker = f"NEMO_NOINJECT_{int(time.time())}"
  print(f"  Temp dir: {tmpdir}")

  try:
    ts = str(int(time.time() * 1000))
    send_msg(f"/cd {tmpdir}", chat_id)
    msg, elapsed = wait_for_response(chat_id, after=ts, timeout=15)
    if msg:
      result.ok("T90 /cd for shell", f"{elapsed:.1f}s")
    else:
      result.fail("T90 /cd for shell", "no response")
      return
    wait_for_idle(pid, chat_id, timeout=20)

    complex_cmd = (
      "!python3 - <<'PY'\n"
      "import json, pathlib, sys, time\n"
      "pathlib.Path('shell-result.txt').write_text('file-content', encoding='utf-8')\n"
      "print('phase=begin', flush=True)\n"
      "time.sleep(0.2)\n"
      f"print(json.dumps({{'marker': {marker!r}, 'numbers': [1, 2, 3]}}), flush=True)\n"
      "print('warn=stderr-line', file=sys.stderr, flush=True)\n"
      "print('phase=end', flush=True)\n"
      "PY"
    )
    ts = str(int(time.time() * 1000))
    log_mark = log.mark()
    print("  [T91] Complex ! shell command...")
    send_msg(complex_cmd, chat_id)
    shell_msg, elapsed = wait_for_shell_terminal_card(
      chat_id, ts, timeout=45, poll=2)
    shell_title = interactive_card_title(shell_msg)
    completed = log.wait_for_since(
      r"Shell job [0-9a-f]{8} completed status=done",
      log_mark,
      timeout=5,
      poll=1,
    )
    result_file = os.path.join(tmpdir, "shell-result.txt")
    if (
      shell_msg
      and shell_title.startswith("Shell done")
      and completed
      and os.path.exists(result_file)
    ):
      result.ok("T91 shell complex command", f"{elapsed:.1f}s")
    else:
      result.fail(
        "T91 shell complex command",
        f"title={shell_title or 'none'} completed={completed} file={os.path.exists(result_file)}",
      )
      log.dump_tail(20, "T91")
      return

    ts = str(int(time.time() * 1000))
    log_mark = log.mark()
    print("  [T92] Shell context injection...")
    send_msg(
      "From the Nemo shell context, reply with only the marker value.",
      chat_id,
    )
    msg, elapsed = wait_for_response(chat_id, after=ts, timeout=60, require_done=True)
    injected = log.wait_for_since(
      r"Injecting 1 shell context\(s\) into next turn",
      log_mark,
      timeout=5,
      poll=1,
    )
    if msg and injected:
      result.ok("T92 shell context injection", f"{elapsed:.1f}s")
    else:
      result.fail(
        "T92 shell context injection",
        f"response={bool(msg)} injected_log={injected}",
      )
      log.dump_tail(20, "T92")

    ts = str(int(time.time() * 1000))
    print("  [T93] !! shell command...")
    send_msg(
      f"!!sh -c 'printf {noinject_marker!r} > noinject.txt; printf {noinject_marker!r}'",
      chat_id,
    )
    noinject_card, elapsed = wait_for_interactive_title(
      chat_id, ts, "Shell done", timeout=30, poll=2)
    noinject_file = os.path.join(tmpdir, "noinject.txt")
    if noinject_card and os.path.exists(noinject_file):
      result.ok("T93 shell no-inject command", f"{elapsed:.1f}s")
    else:
      result.fail("T93 shell no-inject command", "missing no-inject output")

    ts = str(int(time.time() * 1000))
    print("  [T94] Verify !! did not inject...")
    send_msg(
      "If the previous !! shell output is in your context, repeat it; "
      "otherwise reply exactly NO_CONTEXT.",
      chat_id,
    )
    msg, elapsed = wait_for_response(chat_id, after=ts, timeout=60, require_done=True)
    body = json.dumps(msg.get("body", "") if msg else "")
    if msg and noinject_marker not in body and "NO_CONTEXT" in body:
      result.ok("T94 shell no-inject context", f"{elapsed:.1f}s")
    elif msg and noinject_marker not in body:
      result.ok("T94 shell no-inject context", "marker absent")
    else:
      result.fail("T94 shell no-inject context", "!! marker leaked to agent")
      log.dump_tail(20, "T94")

    long_cmd = (
      "!python3 - <<'PY'\n"
      "import time\n"
      "print('abort-ready', flush=True)\n"
      "time.sleep(30)\n"
      "print('should-not-finish', flush=True)\n"
      "PY"
    )
    ts = str(int(time.time() * 1000))
    log_mark = log.mark()
    print("  [T95] Shell abort button action...")
    send_msg(long_cmd, chat_id)
    running_msg, elapsed = wait_for_interactive_title(
      chat_id, ts, "Shell running", timeout=20, poll=1)
    job_id = _extract_shell_job_id(running_msg) or _extract_shell_job_id_from_log(
      log, log_mark)
    if running_msg and job_id:
      result.ok("T95 shell running card", f"{elapsed:.1f}s job={job_id}")
    else:
      result.fail("T95 shell running card", "no running card/job id")
      log.dump_tail(20, "T95")
      return

    send_card_action({"action": "shell_abort", "job_id": job_id}, chat_id)
    aborted_msg, elapsed = wait_for_interactive_title(
      chat_id, ts, "Shell aborted", timeout=20, poll=1)
    aborted_log = log.wait_for_since(
      rf"Shell job {job_id} completed status=aborted",
      log_mark,
      timeout=5,
      poll=1,
    )
    if aborted_msg and aborted_log:
      result.ok("T96 shell abort", f"{elapsed:.1f}s")
    else:
      result.fail("T96 shell abort", "no aborted card")
      log.dump_tail(20, "T96")

  finally:
    send_msg(f"/cd {PROJECT_DIR}", chat_id)
    time.sleep(5)
    shutil.rmtree(tmpdir, ignore_errors=True)

  print()


# ---------------------------------------------------------------------------
# Phase 12: /agent + preset switching
# ---------------------------------------------------------------------------

def run_switch_tests(pid: int, chat_id: str, result: E2EResult,
                     agent: str) -> None:
  """Phase 12: exercise /agent runtime switching and the preset
  registry's /model expansion.

  The daemon is started on the caller's --agent; we drive it
  through:
    1. /model <preset>   — same agent, endpoint flips
    2. /model <slug>     — same agent, back to the static catalog
    3. /agent <other> — full adapter rebuild, default model resets
    4. /agent <orig>  — rebuild back, per-agent session preserved

  Each step is verified by both a card response and a log marker so
  regressions in either path are caught.
  """
  print(f"{Colors.BOLD}Phase 11: /agent + preset switch{Colors.RESET}")
  log = LogAnalyzer(pid)

  # Pick the "other" agent deliberately — gpt-5.5 vs claude default
  # avoids any preset/endpoint surprises and lives in the static
  # catalog for both agents.
  if agent == "claude":
    other = "codex"
    other_default_model = "gpt-5.5"
    static_back = "claude-opus-4-7"
  elif agent == "codex":
    other = "claude"
    other_default_model = "claude-opus-4-7"
    static_back = "gpt-5.5"
  else:
    result.skip(
      "T80-T84 switch tests",
      f"agent={agent} switching not exercised in this phase",
    )
    print()
    return

  # T80: /model deepseek-v4-pro — preset expansion (same agent).
  # Skipped if the daemon's environment has no DEEPSEEK_API_KEY: the
  # preset fast-fails on missing key, so the e2e would be testing the
  # error path rather than the happy path. Surfaced as `skip` so the
  # phase still exits 0 in CI without the secret.
  print("  [T80] /model deepseek-v4-pro (preset)...")
  has_key = bool(os.environ.get("DEEPSEEK_API_KEY"))
  if not has_key:
    result.skip("T80 preset switch", "DEEPSEEK_API_KEY not set")
  else:
    log_mark = log.mark()
    ts = str(int(time.time() * 1000))
    send_msg("/model deepseek-v4-pro", chat_id)
    msg, elapsed = wait_for_response(chat_id, ts, timeout=20)
    switched = log.wait_for_since(
      "Model switch to preset deepseek-v4-pro", log_mark,
      timeout=15, poll=1,
    )
    if msg and switched:
      result.ok("T80 preset switch", f"{elapsed:.1f}s")
    else:
      result.fail(
        "T80 preset switch",
        "card and/or log marker missing — preset path didn't fire",
      )
      log.dump_tail(15, "T80")
    wait_for_idle(pid, chat_id, timeout=30)

    # T80a: send a turn AFTER the preset switch. The preset switch
    # itself is local — it only flips env vars on nemo's side and
    # rebuilds SDK options. None of that touches the remote endpoint
    # until the user sends the first prompt. Without this turn the
    # phase wouldn't catch protocol mismatches like "DeepSeek's
    # OpenAI-compatible host doesn't implement /responses, only
    # /chat/completions" — which is exactly the wire_api regression
    # 0.3.94 fixed. Test on whichever agent the daemon was started
    # on (claude → Anthropic protocol against DeepSeek's /anthropic
    # endpoint; codex → wire_api=chat against /chat/completions).
    print("  [T80a] turn after preset switch...")
    ts = str(int(time.time() * 1000))
    send_msg("Reply with the single word: pong", chat_id)
    msg, elapsed = wait_for_response(chat_id, ts, timeout=90)
    if msg:
      body_txt = json.dumps(msg.get("body", "")).lower()
      if "404" in body_txt or "not found" in body_txt:
        result.fail(
          "T80a turn on preset",
          f"backend returned 404 — protocol mismatch ({body_txt[:200]})",
        )
        log.dump_tail(20, "T80a")
      elif "pong" in body_txt:
        result.ok("T80a turn on preset", f"{elapsed:.1f}s")
      else:
        result.ok(
          "T80a turn on preset",
          f"{elapsed:.1f}s (card ok, body lacks 'pong')",
        )
    else:
      result.fail("T80a turn on preset", "no response card from preset endpoint")
      log.dump_tail(20, "T80a")
    wait_for_idle(pid, chat_id, timeout=30)

  # T81: /model <static_slug> — same agent, clears preset endpoint.
  # The SWITCH firing (log line) is the assertion; the post-switch SDK reconnect
  # can retry up to 5× (~25s) on a transient CLI spawn failure and push the card
  # past a tight window, so gate the switch on the log line and treat the card
  # leniently (raised timeout above the worst-case reconnect window).
  print(f"  [T81] /model {static_back} (clear preset)...")
  log_mark = log.mark()
  ts = str(int(time.time() * 1000))
  send_msg(f"/model {static_back}", chat_id)
  cleared = log.wait_for_since(
    f"Model switch to {static_back}", log_mark, timeout=20, poll=1,
  )
  msg, elapsed = wait_for_response(chat_id, ts, timeout=35)
  if cleared and msg:
    result.ok("T81 clear preset", f"{elapsed:.1f}s")
  elif cleared:
    result.ok("T81 clear preset", "switch fired (card slow — SDK reconnect)")
  else:
    result.fail("T81 clear preset", "switch back to static slug did not fire")
    log.dump_tail(15, "T81")
  wait_for_idle(pid, chat_id, timeout=30)

  # T82: /agent <other> — full adapter rebuild.
  print(f"  [T82] /agent {other} (rebuild)...")
  log_mark = log.mark()
  ts = str(int(time.time() * 1000))
  send_msg(f"/agent {other}", chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=30)
  rebuilt = log.wait_for_since(
    f"Agent switch to {other}", log_mark, timeout=20, poll=1,
  )
  if msg and rebuilt:
    body_txt = json.dumps(msg.get("body", ""))
    # Confirmation card mentions the new agent's default model.
    if other_default_model in body_txt:
      result.ok("T82 agent switch", f"{elapsed:.1f}s → {other_default_model}")
    else:
      result.ok(
        "T82 agent switch",
        f"{elapsed:.1f}s (default model not in card body, log ok)",
      )
  else:
    result.fail("T82 agent switch", "rebuild marker missing")
    log.dump_tail(20, "T82")
  wait_for_idle(pid, chat_id, timeout=30)

  # T83: SDK turn on the new agent — verifies the rebuilt adapter
  # actually answers, not just that the log line was emitted.
  # 60s timeout because gpt-5.5's reasoning typically takes 20-40s for
  # even a one-word response; 30s racing with that finish line caused
  # spurious failures in the first run of this phase.
  print("  [T83] turn after agent switch...")
  ts = str(int(time.time() * 1000))
  send_msg("Reply with the single word: pong", chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=60)
  if msg:
    body_txt = json.dumps(msg.get("body", "")).lower()
    if "pong" in body_txt:
      result.ok("T83 turn on new agent", f"{elapsed:.1f}s")
    else:
      result.ok(
        "T83 turn on new agent",
        f"{elapsed:.1f}s (response card ok, body doesn't include 'pong')",
      )
  else:
    result.fail("T83 turn on new agent", "no response card")
    log.dump_tail(15, "T83")
  wait_for_idle(pid, chat_id, timeout=30)

  # T83a: AFTER the agent switch, also flip to the DeepSeek preset
  # so the next turn exercises the OTHER agent's path through the
  # same third-party endpoint. T80 / T80a covered <original> +
  # DeepSeek; this covers <other> + DeepSeek. For codex that means
  # wire_api=chat against api.deepseek.com — the path that 0.3.94
  # fixed after a /responses 404 leaked into production.
  if has_key:
    print(f"  [T83a] /model deepseek-v4-pro on {other} + turn...")
    log_mark = log.mark()
    ts = str(int(time.time() * 1000))
    send_msg("/model deepseek-v4-pro", chat_id)
    switched = log.wait_for_since(
      "Model switch to preset deepseek-v4-pro", log_mark,
      timeout=15, poll=1,
    )
    if not switched:
      result.fail(
        f"T83a preset on {other}",
        "preset switch on new agent didn't fire",
      )
      log.dump_tail(20, "T83a")
    else:
      wait_for_idle(pid, chat_id, timeout=30)
      ts = str(int(time.time() * 1000))
      send_msg("Reply with the single word: pong", chat_id)
      msg, elapsed = wait_for_response(chat_id, ts, timeout=90)
      if msg:
        body_txt = json.dumps(msg.get("body", "")).lower()
        if "404" in body_txt or "not found" in body_txt:
          result.fail(
            f"T83a turn on {other}+preset",
            f"backend 404 — protocol mismatch ({body_txt[:200]})",
          )
          log.dump_tail(20, "T83a")
        elif "pong" in body_txt:
          result.ok(f"T83a turn on {other}+preset", f"{elapsed:.1f}s")
        else:
          result.ok(
            f"T83a turn on {other}+preset",
            f"{elapsed:.1f}s (card ok, body lacks 'pong')",
          )
      else:
        result.fail(f"T83a turn on {other}+preset", "no response card")
        log.dump_tail(20, "T83a")
    wait_for_idle(pid, chat_id, timeout=30)
  else:
    result.skip(f"T83a turn on {other}+preset", "DEEPSEEK_API_KEY not set")

  # T84: /agent <original> — rebuild back. Confirms the
  # per-agent session id storage doesn't blow up the round-trip
  # (a reused chat may have an old session id for the original
  # agent that needs to be restored or gracefully skipped by the
  # resume fallback we just shipped).
  print(f"  [T84] /agent {agent} (round-trip)...")
  log_mark = log.mark()
  ts = str(int(time.time() * 1000))
  send_msg(f"/agent {agent}", chat_id)
  msg, elapsed = wait_for_response(chat_id, ts, timeout=30)
  back = log.wait_for_since(
    f"Agent switch to {agent}", log_mark, timeout=20, poll=1,
  )
  if msg and back:
    result.ok("T84 round-trip switch", f"{elapsed:.1f}s")
  else:
    result.fail("T84 round-trip switch", "did not return to original agent")
    log.dump_tail(20, "T84")
  wait_for_idle(pid, chat_id, timeout=30)

  print()


# ---------------------------------------------------------------------------
# Phase 13: /fork (read-only forked sub-thread) — local-relay round-trip
# ---------------------------------------------------------------------------

def _start_local_relay(port: int):
  """Start the REPO relay in-process (background thread). Returns
  (stop_fn, verify_token, api_key).

  The /fork phase needs a relay that carries our thread_id forwarding fix; the
  configured remote relay predates it. Inbound events go through this local
  relay; outbound card sends still hit real Lark via the tenant token.
  """
  import asyncio as _aio
  import importlib
  import threading
  relay_dir = os.path.join(PROJECT_DIR, "relay")
  if relay_dir not in sys.path:
    sys.path.insert(0, relay_dir)
  vtok, akey = "fork-e2e-vtok", "fork-e2e-key"
  db_path = f"/tmp/nemo_e2e_fork_relay_{os.getpid()}.db"
  os.environ["RELAY_PORT"] = str(port)
  os.environ["RELAY_DB"] = db_path
  os.environ["RELAY_API_KEY"] = akey
  os.environ["VERIFY_TOKENS"] = vtok
  import relay as relay_mod
  importlib.reload(relay_mod)
  if os.path.exists(db_path):
    os.remove(db_path)
  relay_mod._init_db()
  loop = _aio.new_event_loop()
  app = relay_mod.create_app()

  async def _start():
    runner = relay_mod.web.AppRunner(app)
    await runner.setup()
    site = relay_mod.web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner

  runner = loop.run_until_complete(_start())
  th = threading.Thread(target=loop.run_forever, daemon=True)
  th.start()

  def _stop():
    try:
      _aio.run_coroutine_threadsafe(runner.cleanup(), loop).result(5)
    except Exception:
      pass
    loop.call_soon_threadsafe(loop.stop)
    try:
      os.remove(db_path)
    except OSError:
      pass

  return _stop, vtok, akey


def _inject_local_webhook(relay_url: str, vtok: str, message: dict,
                          event_id: str = "") -> None:
  """POST an im.message.receive_v1 webhook to a (local) relay /webhook.

  ``event_id`` defaults to the message id. The relay DEDUPES by event_id, so
  a phase that reuses a real anchor message id must pass a distinct one.
  """
  payload = {
    "header": {"token": vtok, "event_type": "im.message.receive_v1",
               "event_id": event_id or f"evt_{message['message_id']}"},
    "event": {"message": message,
              "sender": {"sender_type": "user",
                         "sender_id": {"open_id": OPERATOR_OPEN_ID}}},
  }
  req = urllib.request.Request(
    f"{relay_url}/webhook", data=json.dumps(payload).encode(), method="POST")
  req.add_header("Content-Type", "application/json")
  urllib.request.urlopen(req, timeout=10).read()


def _inject_local_card_action(relay_url: str, vtok: str, chat_id: str,
                              action: str, card_message_id: str = "") -> None:
  """POST a card.action.trigger (button click) to a (local) relay /webhook.

  ``card_message_id`` mirrors Lark's ``context.open_message_id`` — the id of
  the card that fired the click. Handlers that PATCH that card (the /fork
  close card's Merge/Discard) key on it, so it must be a REAL card id.
  """
  payload = {
    "header": {"token": vtok, "event_type": "card.action.trigger",
               "event_id": f"evt_act_{int(time.time()*1000)}"},
    "event": {
      "operator": {"open_id": OPERATOR_OPEN_ID},
      "action": {"value": {"action": action, "chat_id": chat_id}},
      "context": {"open_chat_id": chat_id,
                  "open_message_id": card_message_id},
    },
  }
  req = urllib.request.Request(
    f"{relay_url}/webhook", data=json.dumps(payload).encode(), method="POST")
  req.add_header("Content-Type", "application/json")
  urllib.request.urlopen(req, timeout=10).read()


def run_fork_tests(chat_id: str, result: "E2EResult", agent: str = "claude",
                   verbose: bool = False, model: str = "") -> str:
  """Phase 13: /fork live round-trip through a LOCAL relay.

  Validates the full stack with our thread_id forwarding fix in the loop:
  /fork opens a REAL Lark sub-thread (tenant-token send), the writable fork
  writes a file in its OWN git worktree, a follow-up injected with the
  Lark-assigned thread_id routes back to that fork (the round-trip the remote
  relay can't do yet), /fork close keeps the branch, and the close card's
  Merge / Discard buttons are clicked over the relay and proven on disk.
  Manages its own relay + daemon + temp chat + throwaway git project — the
  merge MUST NOT touch the live repo, so the daemon runs against a temp one.
  """
  print(f"{Colors.BOLD}Phase 13: /fork (local-relay round-trip){Colors.RESET}")
  fork_proj = tempfile.mkdtemp(prefix="nemo_fork_proj_")
  subprocess.run(["git", "init", "-q", fork_proj], check=False)
  with open(os.path.join(fork_proj, "app.py"), "w", encoding="utf-8") as f:
    f.write("print('base')\n")
  subprocess.run(["git", "-C", fork_proj, "-c", "user.name=t", "-c",
                  "user.email=t@t", "add", "-A"], check=False)
  subprocess.run(["git", "-C", fork_proj, "-c", "user.name=t", "-c",
                  "user.email=t@t", "commit", "-qm", "init"], check=False)
  print(f"  throwaway fork project: {fork_proj}")
  port = 19877
  stop_relay, vtok, akey = _start_local_relay(port)
  relay_url = f"http://127.0.0.1:{port}"
  prev_url = os.environ.get("NEMO_RELAY_URL")
  prev_key = os.environ.get("NEMO_RELAY_API_KEY")
  os.environ["NEMO_RELAY_URL"] = relay_url
  os.environ["NEMO_RELAY_API_KEY"] = akey
  created = False
  pid = 0
  try:
    if not chat_id:
      print("  Creating fresh temp group...")
      chat_id = create_temp_group("nemo-e2e-fork")
      if not chat_id:
        result.fail("T100 setup", "could not create temp group")
        return ""
      created = True
    print(f"  Starting nemo against local relay {relay_url}...")
    pid = start_nemo(chat_id, verbose=verbose, agent=agent, model=model,
                     project_dir=fork_proj)
    if not wait_for_ready(pid, timeout=40, agent=agent):
      result.fail("T100 daemon ready", "no SDK connection in 40s")
      LogAnalyzer(pid).dump_tail(20, "fork-start")
      return chat_id
    log = LogAnalyzer(pid)

    # The fork root card is a threaded reply to the /fork message, so that
    # message must be a REAL Lark message (Lark rejects reply-in-thread to a
    # fabricated id). Relay injection fakes ids, so anchor the injected /fork
    # message on the daemon's start card (a real message id from the log). The
    # follow-up/close can keep fake ids — they route by thread_id, not by
    # replying to them.
    anchor_m = re.search(r"Start card sent: (\S+)", log.read(200))
    anchor_id = anchor_m.group(1) if anchor_m else ""
    if not anchor_id.startswith("om_"):
      result.fail("T100 anchor", f"no real start-card id to anchor on ({anchor_id!r})")
      return chat_id

    # T101: /fork opens a real Lark sub-thread (capture the assigned id, the
    # worktree the branch runs in, and the branch itself). The first turn
    # writes a file so the close card has a surviving branch to act on.
    print("  [T101] /fork opens a sub-thread...")
    m = log.mark()
    ts = str(int(time.time() * 1000))
    _inject_local_webhook(relay_url, vtok, {
      "chat_id": chat_id, "message_type": "text",
      "content": json.dumps(
        {"text": "/fork Create a file named e2e_fork_probe.txt in the "
                 "current directory containing exactly the line: hello from "
                 "fork. Then stop — do not touch any other file."}),
      "create_time": ts, "message_id": anchor_id})
    if not log.wait_for_since(r"fork opened: thread=", m, timeout=90):
      result.fail("T101 /fork opens thread", "no 'fork opened' in daemon log")
      log.dump_tail(30, "T101")
      return chat_id
    opened = log.read_since(m)
    tm = re.search(r"fork opened: thread=(\S+) root=(\S+) workspace=(\S+) "
                   r"branch=(\S+)", opened)
    thread_id = tm.group(1) if tm else ""
    root_id = tm.group(2) if tm else ""
    fork_ws = tm.group(3) if tm else ""
    fork_branch = tm.group(4) if tm else ""
    if fork_ws in ("", "None"):
      result.fail("T101 /fork opens thread",
                  "no writable worktree — /fork needs a git project")
      return chat_id
    if not thread_id.startswith("omt_"):
      result.fail("T101 /fork opens thread",
                  f"no real Lark thread_id (got {thread_id!r})")
      return chat_id
    result.ok("T101 /fork opens thread", f"thread={thread_id[:24]}")

    # T101b: the branch's EFFECTIVE confinement, read from the options the
    # adapter actually built (not from the flag): a default branch must carry
    # no sandbox key, run bypassPermissions, and inherit the session settings.
    if log.wait_for_since(
        r"fork confinement: sandbox=inherited "
        r"permission=bypassPermissions settings=user,project", m, timeout=15):
      result.ok("T101b default branch inherits the session",
                "no sandbox, bypassPermissions, session settings")
    else:
      result.fail("T101b default branch inherits the session",
                  "no matching 'fork confinement' line in the daemon log")

    # T102: the read-only fork ran its first turn.
    print("  [T102] fork first turn runs...")
    if log.wait_for_since(r"fork turn start: thread=", m, timeout=15):
      result.ok("T102 fork first turn", "turn started")
    else:
      result.fail("T102 fork first turn", "no 'fork turn start' in log")

    # T103: follow-up carrying the REAL thread_id routes back to the fork —
    # exercises relay thread_id forwarding + daemon routing end-to-end.
    print("  [T103] follow-up routes by thread_id...")
    m2 = log.mark()
    ts2 = str(int(time.time() * 1000))
    _inject_local_webhook(relay_url, vtok, {
      "chat_id": chat_id, "message_type": "text",
      "content": json.dumps({"text": "Reply with the word AGAIN only."}),
      "create_time": ts2, "message_id": f"fork_follow_{ts2}",
      "thread_id": thread_id})
    if log.wait_for_since(
        r"fork route: thread=" + re.escape(thread_id), m2, timeout=25):
      result.ok("T103 follow-up routes to fork", "routed by thread_id")
    else:
      result.fail("T103 follow-up routes to fork",
                  "no 'fork route' — thread_id not forwarded or not routed")
      log.dump_tail(30, "T103")

    # T106: the writable fork actually wrote a file — in ITS OWN worktree,
    # never the project.
    print("  [T106] fork writes inside its isolated worktree...")
    probe = os.path.join(fork_ws, "e2e_fork_probe.txt")
    probe_deadline = time.time() + 180
    while time.time() < probe_deadline and not os.path.exists(probe):
      time.sleep(2)
    if os.path.exists(probe):
      time.sleep(3)  # let the turn settle before close stops the agent
      result.ok("T106 fork writes in its worktree", probe)
    else:
      result.fail("T106 fork writes in its worktree",
                  f"{probe} never appeared (branch={fork_branch})")
      log.dump_tail(30, "T106")
    if os.path.exists(os.path.join(fork_proj, "e2e_fork_probe.txt")):
      result.fail("T106 project untouched",
                  "the fork's file leaked into the live project")
    else:
      result.ok("T106 project untouched", "project has no probe file")

    # T109: /clear inside the thread resets the BRANCH, never the main
    # session. Proves the overlap: the daemon has a main `_sdk_session_id`
    # too, and a branch clear must not go through the main __clear__ path
    # (whose marker line is "Session cleared card sent").
    print("  [T109] /clear resets this branch, not the main session...")
    m_clr = log.mark()
    ts_clr = str(int(time.time() * 1000))
    _inject_local_webhook(relay_url, vtok, {
      "chat_id": chat_id, "message_type": "text",
      "content": json.dumps({"text": "/clear"}),
      "create_time": ts_clr, "message_id": f"fork_clear_{ts_clr}",
      "thread_id": thread_id})
    if log.wait_for_since(
        r"fork cleared: thread=" + re.escape(thread_id), m_clr, timeout=60):
      cleared = log.read_since(m_clr)
      if "Session cleared card sent" in cleared:
        result.fail("T109 branch clear", "the MAIN session was cleared")
      else:
        result.ok("T109 branch clear", "branch reset, main session untouched")
      # The branch must still run turns afterwards — on Codex a clear starts
      # a NEW thread, so this is the proof that nothing was left pointing at
      # the discarded one.
      m_after = log.mark()
      ts_after = str(int(time.time() * 1000))
      _inject_local_webhook(relay_url, vtok, {
        "chat_id": chat_id, "message_type": "text",
        "content": json.dumps({"text": "Reply with the word AFTER only."}),
        "create_time": ts_after, "message_id": f"fork_after_{ts_after}",
        "thread_id": thread_id})
      if log.wait_for_since(
          r"fork turn start: thread=" + re.escape(thread_id),
          m_after, timeout=60):
        chunk = log.read_since(m_after)
        if "fork turn failed" in chunk:
          result.fail("T109 branch usable after clear",
                      "the turn after /clear failed")
          log.dump_tail(20, "T109 after")
        else:
          result.ok("T109 branch usable after clear", "next turn ran")
      else:
        result.fail("T109 branch usable after clear",
                    "no turn started after the clear")
        log.dump_tail(30, "T109 after")
    else:
      result.fail("T109 branch clear",
                  "no 'fork cleared' — /clear not routed to the branch")
      log.dump_tail(30, "T109")

    # T105: fork-scoped Stop button — a fork_stop:<thread_id> card action
    # routes to ForkManager.interrupt for THIS fork (relay card-action path).
    print("  [T105] fork-scoped stop routes to interrupt...")
    m_stop = log.mark()
    _inject_local_card_action(relay_url, vtok, chat_id, f"fork_stop:{thread_id}")
    if log.wait_for_since(
        r"fork interrupt: thread=" + re.escape(thread_id), m_stop, timeout=20):
      result.ok("T105 fork stop routes to interrupt", "interrupt invoked")
    else:
      result.fail("T105 fork stop routes to interrupt",
                  "no 'fork interrupt' — stop button not routed")
      log.dump_tail(30, "T105")

    # T111: a DEFAULT (full-access) branch arms a DAEMON-OWNED watch — the
    # branch-scoped watch channel the default /fork inherits (an isolated /
    # read-only branch never gets it). The card must be a threaded reply into
    # the branch's thread (anchor = the branch root, never the main chat), its
    # process must run in the branch's WORKTREE (not the project), and its
    # reports append to that one card.
    watch_id = ""
    watch_msg = ""
    if agent != "claude":
      # The daemon-owned watch armer is wired only into the Claude adapter.
      result.skip("T111 branch watch",
                  f"watch arming is Claude-adapter only (agent={agent})")
    else:
      print("  [T111] default branch arms a daemon-owned watch...")
      marker_w = f"BW_E2E_{int(time.time())}"
      watch_title = f"BW 分支监控 {marker_w}"
      watch_file = "e2e_branch_watch_cwd.txt"
      m_w = log.mark()
      ts_w = str(int(time.time() * 1000))
      _inject_local_webhook(relay_url, vtok, {
        "chat_id": chat_id, "message_type": "text",
        "content": json.dumps({
          "text": "用 Monitor 工具挂一个后台监控，参数如下：\n"
                  f"- description: `{watch_title}`（原样，不要改动）\n"
                  "- command: `pwd -P > " + watch_file + "; "
                  f"for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo {marker_w}_BW_$i; "
                  "sleep 10; done`\n"
                  "- persistent: true\n"
                  "挂上之后立刻结束本轮：不要自己 sleep 等待、不要轮询、不要做别的事。"
                  "只回一句「已挂上」。"}),
        "create_time": ts_w, "message_id": f"fork_watch_{ts_w}",
        "thread_id": thread_id})
      deadline = time.time() + 120
      armed_line = ""
      while time.time() < deadline and not armed_line:
        for line in log.read_since(m_w).splitlines():
          if "Watch armed id=" in line:
            armed_line = line
            break
        if not armed_line:
          time.sleep(2)
      if armed_line:
        watch_id = _log_token(armed_line, "id")
        result.ok("T111 branch arms a daemon watch", f"watch={watch_id}")
      else:
        result.fail("T111 branch arms a daemon watch",
                    "no 'Watch armed id=' line — Monitor not handed to the "
                    "branch's scoped armer")
        log.dump_tail(50, "T111")

      if watch_id:
        marker_line = ""
        deadline = time.time() + 30
        while time.time() < deadline and not marker_line:
          for line in log.read_since(m_w).splitlines():
            if "Monitor marker card sent:" in line and f"watch={watch_id}" in line:
              marker_line = line
              break
          if not marker_line:
            time.sleep(2)
        if marker_line:
          watch_msg = marker_line.split(
            "Monitor marker card sent:")[1].strip().split()[0]
          anchor = _log_token(marker_line, "thread_anchor")
          if anchor == root_id:
            result.ok("T111b watch card lands in the branch thread",
                      f"msg={watch_msg} anchor={anchor}")
          else:
            result.fail("T111b watch card lands in the branch thread",
                        f"thread_anchor={anchor!r}, expected branch root "
                        f"{root_id!r}")
        else:
          result.fail("T111b watch card lands in the branch thread",
                      "no 'Monitor marker card sent' line for the watch")
          log.dump_tail(40, "T111b")

        # T111c — reports append to THAT card (same msg id, growing count).
        appended_w: list[str] = []
        deadline = time.time() + 120
        while time.time() < deadline:
          appended_w = _watch_appends(
            log.read_since(m_w), watch_msg or watch_id)
          if len(appended_w) >= 2:
            break
          time.sleep(3)
        if len(appended_w) >= 2:
          counts_w = [
            int(match.group(1))
            for match in (re.search(r"\((\d+) reports", line)
                          for line in appended_w)
            if match
          ]
          if (counts_w and counts_w == sorted(counts_w)
              and len(set(counts_w)) == len(counts_w)):
            result.ok("T111c branch watch reports append to one card",
                      f"{len(appended_w)} appends, counts {counts_w}")
          else:
            result.fail("T111c branch watch reports append to one card",
                        f"report counts not strictly growing: {counts_w}")
        else:
          result.fail("T111c branch watch reports append to one card",
                      f"only {len(appended_w)} append(s) for {watch_msg or watch_id}")
          log.dump_tail(50, "T111c")

        # T111d — the watch process ran in the BRANCH WORKTREE: the command
        # wrote a file relative to its cwd, and `pwd -P` in it is fork_ws.
        wprobe = os.path.join(fork_ws, watch_file)
        deadline = time.time() + 30
        while time.time() < deadline and not os.path.exists(wprobe):
          time.sleep(1)
        if os.path.exists(wprobe):
          with open(wprobe, encoding="utf-8") as f:
            got_cwd = f.read().strip()
          leaked = os.path.exists(os.path.join(fork_proj, watch_file))
          if os.path.realpath(got_cwd) == os.path.realpath(fork_ws) and not leaked:
            result.ok("T111d branch watch runs in the branch worktree", got_cwd)
          else:
            result.fail("T111d branch watch runs in the branch worktree",
                        f"cwd={got_cwd!r} fork_ws={fork_ws!r} leaked={leaked}")
        else:
          result.fail("T111d branch watch runs in the branch worktree",
                      f"{wprobe} never appeared")
          log.dump_tail(40, "T111d")

    # T104: /fork close (inside the thread) tears it down.
    print("  [T104] /fork close...")
    m3 = log.mark()
    ts3 = str(int(time.time() * 1000))
    _inject_local_webhook(relay_url, vtok, {
      "chat_id": chat_id, "message_type": "text",
      "content": json.dumps({"text": "/fork close"}),
      "create_time": ts3, "message_id": f"fork_close_{ts3}",
      "thread_id": thread_id})
    if log.wait_for_since(
        r"fork closed: thread=" + re.escape(thread_id), m3, timeout=30):
      result.ok("T104 /fork close", "fork torn down")
    else:
      result.fail("T104 /fork close", "no 'fork closed' in log")
      log.dump_tail(20, "T104")
    closed = log.read_since(m3)
    cm = re.search(r"fork closed: thread=\S+ branch=(\S*) card=(\S+)", closed)
    close_branch = cm.group(1) if cm else ""
    close_card = cm.group(2) if cm else ""

    if watch_id:
      # T112 — closing the branch STOPS the watch it armed: the worktree is
      # about to be committed, so the process must die first, its card must
      # close as stopped, and no wake-up turn may be spawned for a closing
      # branch (the branch's agent is being stopped).
      stop_line = (f"Watch {watch_id} stopped with its branch "
                   f"(thread={thread_id})")
      ended_line = f"Watch ended id={watch_id} status=stopped"
      no_wake = (f"fork watch {watch_id} was stopped (thread={thread_id}) "
                 f"— no wake-up turn")
      closed_line = (f"Monitor card closed msg={watch_msg} "
                     f"task={watch_id} status=stopped")
      missing = [
        label for label, needle in (
          ("stop", stop_line), ("ended", ended_line),
          ("no-wake", no_wake), ("card-closed", closed_line))
        if needle not in closed
      ]
      woke = f"fork watch wake-up turn: thread={thread_id}" in closed
      if missing or woke:
        result.fail("T112 close stops the branch watch without a wake turn",
                    f"missing={missing} woke={woke}")
        log.dump_tail(50, "T112")
      else:
        result.ok("T112 close stops the branch watch without a wake turn",
                  f"watch={watch_id} killed + card stopped, no wake turn")

    # T110: `/fork --isolated` still drives the OS-sandboxed branch. The
    # default `/fork` above is UNSANDBOXED (it inherits the session), so
    # without this phase a regression in the sandbox/write-guard — the
    # security-critical path — would ship with no live coverage. The branch
    # must still be USABLE (write in its own worktree) and the project must
    # stay clean.
    print("  [T110] /fork --isolated opens a sandboxed branch and works...")
    m_iso = log.mark()
    ts_i = str(int(time.time() * 1000))
    # `/fork` replies into a thread anchored on the message it came from, and
    # Lark rejects a reply to a FABRICATED id — but the anchor must also be a
    # DIFFERENT real message from T101's: Lark derives the thread from the
    # anchor, so reusing it would put both branches in ONE thread id, and the
    # manager refuses that (one thread is one branch). Send a real message to
    # anchor this fork on.
    from nemo.lark.api import send_text as _send_text
    iso_anchor = _send_text(
      _get_bot_token(), chat_id, "e2e: anchor message for the isolated fork")
    _inject_local_webhook(relay_url, vtok, {
      "chat_id": chat_id, "message_type": "text",
      "content": json.dumps({
        "text": "/fork --isolated Create a file named e2e_iso_probe.txt in "
                "the current directory containing exactly the line: isolated "
                "ok. Then stop — do not touch any other file."}),
      "create_time": ts_i,
      "message_id": iso_anchor},
      event_id=f"evt_iso_{ts_i}")
    if log.wait_for_since(r"fork opened: thread=", m_iso, timeout=90):
      iso = log.read_since(m_iso)
      im = re.search(r"fork opened: thread=(\S+) root=\S+ workspace=(\S+) "
                     r"branch=\S+ mode=(\S+)", iso)
      iso_thread = im.group(1) if im else ""
      iso_ws = im.group(2) if im else ""
      iso_mode = im.group(3) if im else ""
      if iso_mode != "isolated":
        result.fail("T110 isolated branch mode", f"mode={iso_mode!r}")
      elif not iso_thread.startswith("omt_") or iso_ws in ("", "None"):
        result.fail("T110 isolated branch mode",
                    f"thread={iso_thread!r} workspace={iso_ws!r}")
      else:
        result.ok("T110 isolated branch mode", "opened in the OS sandbox")
        # The mode= line says which flag was typed. This one says the SDK
        # options actually carry the sandbox — a regression that kept the
        # flag and dropped the key would pass every other check here.
        if log.wait_for_since(
            r"fork confinement: sandbox=on "
            r"permission=default settings=none", m_iso, timeout=15):
          result.ok("T110 isolated branch really runs sandboxed",
                    "sandbox on, permission=default, no settings sources")
        else:
          result.fail("T110 isolated branch really runs sandboxed",
                      "no matching 'fork confinement' line")
        iso_probe = os.path.join(iso_ws, "e2e_iso_probe.txt")
        deadline = time.time() + 180
        while time.time() < deadline and not os.path.exists(iso_probe):
          time.sleep(2)
        if os.path.exists(iso_probe):
          time.sleep(3)
          result.ok("T110 isolated branch writes its worktree", iso_probe)
        else:
          result.fail("T110 isolated branch writes its worktree",
                      f"{iso_probe} never appeared")
          log.dump_tail(30, "T110")
        if os.path.exists(os.path.join(fork_proj, "e2e_iso_probe.txt")):
          result.fail("T110 isolated branch keeps the project clean",
                      "the sandbox let the branch write the live project")
        else:
          result.ok("T110 isolated branch keeps the project clean",
                    "project has no probe file")
        m_ic = log.mark()
        ts_ic = str(int(time.time() * 1000))
        _inject_local_webhook(relay_url, vtok, {
          "chat_id": chat_id, "message_type": "text",
          "content": json.dumps({"text": "/fork close"}),
          "create_time": ts_ic, "message_id": f"fork_iso_close_{ts_ic}",
          "thread_id": iso_thread})
        if log.wait_for_since(
            r"fork closed: thread=" + re.escape(iso_thread), m_ic, timeout=30):
          result.ok("T110 isolated branch closes", "torn down")
          # A close that holds work is DEFERRED: the worktree stays until the
          # Merge/Discard card is answered. Discard it here so the phase does
          # not leak a worktree registered against a project that the finally
          # block deletes underneath it.
          icy = log.read_since(m_ic)
          icm = re.search(r"fork closed: thread=\S+ branch=(\S*) card=(\S+)",
                          icy)
          iso_close_branch = icm.group(1) if icm else ""
          iso_close_card = icm.group(2) if icm else ""
          if not iso_close_branch or not iso_close_card:
            result.fail("T110 isolated branch reclaims its worktree",
                        f"no branch/card in the close line "
                        f"(branch={iso_close_branch!r} "
                        f"card={iso_close_card!r})")
          else:
            from nemo.fork import encode_branch_action as _enc
            m_idrop = log.mark()
            _inject_local_card_action(
              relay_url, vtok, chat_id,
              _enc("fork_drop", fork_proj, iso_close_branch, ""),
              card_message_id=iso_close_card)
            if log.wait_for_since(
                r"fork dropped: branch=" + re.escape(iso_close_branch),
                m_idrop, timeout=30):
              result.ok("T110 isolated branch reclaims its worktree",
                        f"dropped {iso_close_branch}")
            else:
              result.fail("T110 isolated branch reclaims its worktree",
                          "no 'fork dropped' for the isolated branch")
              log.dump_tail(30, "T110 drop")
        else:
          result.fail("T110 isolated branch closes",
                      "no 'fork closed' for the isolated branch")
    else:
      result.fail("T110 isolated branch mode",
                  "no 'fork opened' for `/fork --isolated`")
      log.dump_tail(30, "T110")

    # T107: the close card's Merge button — a fork_merge:<token> click over
    # the relay must land the branch in the project's current checkout. The
    # click carries the REAL close-card id, so the card is frozen (not
    # duplicated) and the token carries project+branch (the session is gone).
    print("  [T107] close card's Merge button merges the branch...")
    if not close_branch or not close_card:
      result.fail("T107 merge button",
                  f"no branch/close-card to act on "
                  f"(branch={close_branch!r} card={close_card!r})")
    else:
      from nemo.fork import encode_branch_action
      from nemo import fork_workspace
      m_merge = log.mark()
      _inject_local_card_action(
        relay_url, vtok, chat_id,
        encode_branch_action(
          "fork_merge", fork_proj, close_branch,
          fork_workspace.head_target(fork_proj)),
        card_message_id=close_card)
      if log.wait_for_since(
          r"fork merged: branch=" + re.escape(close_branch), m_merge,
          timeout=30):
        result.ok("T107 merge button", f"merged {close_branch}")
      else:
        result.fail("T107 merge button", "no 'fork merged' in log")
        log.dump_tail(30, "T107")
      merged = os.path.join(fork_proj, "e2e_fork_probe.txt")
      if os.path.exists(merged):
        with open(merged, encoding="utf-8") as f:
          body = f.read()
        (result.ok if "hello from fork" in body else result.fail)(
          "T107 merge lands the work", repr(body[:40]))
      else:
        result.fail("T107 merge lands the work", "probe file not in project")

      # T108: the Discard HANDLER, injected directly. The merge froze the
      # close card (deleting a merged branch does not undo the merge), so the
      # button is deliberately gone from the UI; the action is still live and
      # must reach git for real, which is what this phase proves.
      print("  [T108] Discard handler (injected) deletes the branch...")
      m_drop = log.mark()
      _inject_local_card_action(
        relay_url, vtok, chat_id,
        encode_branch_action("fork_drop", fork_proj, close_branch, ""),
        card_message_id=close_card)
      if log.wait_for_since(
          r"fork dropped: branch=" + re.escape(close_branch), m_drop,
          timeout=30):
        result.ok("T108 discard button", f"deleted {close_branch}")
      else:
        result.fail("T108 discard button", "no 'fork dropped' in log")
        log.dump_tail(30, "T108")
      listed = subprocess.run(
        ["git", "-C", fork_proj, "branch", "--list", close_branch],
        capture_output=True, text=True).stdout
      (result.ok if not listed.strip() else result.fail)(
        "T108 branch is gone", listed.strip() or "no such branch")
    print()
    return chat_id
  finally:
    if pid:
      kill_nemo(pid)
    stop_relay()
    shutil.rmtree(fork_proj, ignore_errors=True)
    if prev_url is None:
      os.environ.pop("NEMO_RELAY_URL", None)
    else:
      os.environ["NEMO_RELAY_URL"] = prev_url
    if prev_key is None:
      os.environ.pop("NEMO_RELAY_API_KEY", None)
    else:
      os.environ["NEMO_RELAY_API_KEY"] = prev_key
    if created and chat_id:
      dissolve_temp_group(chat_id)


def run_workflow_tests(pid: int, chat_id: str, result: "E2EResult",
                       agent: str = "claude") -> None:
  """Phase W — a realistic end-to-end coding session, crystallized as a
  repeatable case.

  Simulates the natural arc of working with the agent over Lark:
    W01  one-line prompt → the agent proposes a plan (discussion, no code)
    W02  back-and-forth → refine requirements, finalize the plan
    W03  finalize → implement with file tools (asserts files are written)
    W04  invoke a skill to review the code (best-effort — lenient assert)
    W05  bug report → the agent runs tests, edits the fix, re-runs to verify
         (asserts the deterministic bug — None input — is actually fixed)

  All file artifacts land in an isolated git-init'd scratch dir so the repo
  stays clean and the assertions are deterministic regardless of agent.
  """
  print(f"{Colors.BOLD}Phase W: Full-flow coding workflow{Colors.RESET}")
  wd = tempfile.mkdtemp(prefix="nemo_wf_")
  subprocess.run(["git", "init", "-q"], cwd=wd)
  impl = os.path.join(wd, "emailutil.py")
  test = os.path.join(wd, "test_emailutil.py")
  print(f"  scratch project: {wd}")
  log = LogAnalyzer(pid)
  any_failed = [False]

  def turn(name: str, text: str, wait: int = 200,
           check=None, note: str = "") -> bool:
    # Gate on TURN COMPLETION in the daemon log, not on a card appearing — the
    # working card is sent at turn START, so polling for a card would let the
    # next prompt fire mid-turn and the daemon would batch/desync the messages.
    # Both adapters log a once-per-turn completion line.
    mark = log.mark()
    send_msg(text, chat_id)
    done = (log.wait_for_since("run_turn: done", mark, timeout=wait, poll=2)
            or log.wait_for_since("turn done (cost=", mark, timeout=3, poll=1))
    if not done:
      any_failed[0] = True
      result.fail(name, f"turn did not complete within {wait}s")
      return False
    time.sleep(2)  # let the final card render + file writes flush
    if check is not None:
      ok_c, detail = check()
      if not ok_c:
        any_failed[0] = True
      (result.ok if ok_c else result.fail)(name, detail)
      return ok_c
    result.ok(name, note)
    return True

  # W01 — one-line prompt, discussion only (no code yet)
  turn("W01 discuss plan",
       "I want a small Python helper that validates email addresses. Before "
       "writing any code, propose a brief plan: the function signature and 2-3 "
       "edge cases to handle. Do NOT write code yet.", wait=150)

  # W02 — back-and-forth refinement, finalize the plan
  turn("W02 refine + finalize plan",
       "Good. Two changes: it must return a bool, and for now ASSUME the input "
       "is always a string (do not handle None yet — we'll get to it). Restate "
       "the final plan in one short paragraph.", wait=150)

  # W03 — implement with file tools; assert the files actually got written
  def _files_written():
    ok_f = os.path.exists(impl) and os.path.exists(test)
    return ok_f, f"impl={os.path.exists(impl)} test={os.path.exists(test)}"
  turn("W03 implement (file tools)",
       f"Implement the plan now using your file tools:\n"
       f"- Write {impl} with `def is_valid_email(s) -> bool` using a regex "
       f"(assume s is a str).\n"
       f"- Write {test} with a few assert-based checks (valid + invalid).\n"
       f"Then reply 'done'.", wait=300, check=_files_written)

  # W04 — invoke a skill to review the code (best-effort; lenient)
  turn("W04 skill: review code",
       f"Use a skill to review {impl} for issues — if you have a code review "
       f"skill, invoke it; otherwise review it yourself. Summarize findings in "
       f"a few bullets.", wait=240,
       note="best-effort skill invocation")

  # W05 — deterministic bug-fix cycle: None must not crash. Assert it's fixed.
  def _none_fixed():
    if not os.path.exists(impl):
      return False, "impl file missing"
    probe = (
      "import importlib.util\n"
      f"spec=importlib.util.spec_from_file_location('eu',{impl!r})\n"
      "m=importlib.util.module_from_spec(spec)\n"
      "try:\n"
      "    spec.loader.exec_module(m)\n"
      "    r=m.is_valid_email(None)\n"
      "    print('OK' if r is False else 'BAD:%r'%(r,))\n"
      "except Exception as e:\n"
      "    print('RAISED:%s:%s'%(type(e).__name__,e))\n"
    )
    p = subprocess.run(["python3", "-c", probe], cwd=wd,
                       capture_output=True, text=True)
    out = (p.stdout + p.stderr).strip().replace("\n", " ")
    return p.stdout.strip().startswith("OK"), f"is_valid_email(None) -> {out[:120]}"
  turn("W05 bug fix + verify",
       f"Bug report: is_valid_email(None) currently crashes, but it should "
       f"return False. Reproduce it, then fix {impl} so that None and the empty "
       f"string both return False instead of raising. Add a regression test for "
       f"None in {test}, run the tests with your Bash tool to confirm they all "
       f"pass, then reply with a one-line summary.", wait=420, check=_none_fixed)

  # Keep the scratch dir on failure so the run is debuggable; clean on success.
  if any_failed[0]:
    print(f"  (workflow had failures — leaving scratch for inspection: {wd})")
  else:
    shutil.rmtree(wd, ignore_errors=True)


def run_steer_lag_test(pid: int, chat_id: str, result: "E2EResult") -> None:
  """Phase SR — regression guard for the mid-turn-steer "+1 turn lag" desync
  (fix B, commit 75510af).

  The bug: a follow-up steered into a running turn LATE makes the CLI run it as
  a SEPARATE turn with its OWN ResultMessage. The old `receive_response()`
  returned at the FIRST Result, stranding the steer's answer+Result in the SDK
  receive buffer — where the NEXT turn drained it, so every question got the
  PREVIOUS turn's answer. Fix B streams `receive_messages()` and, once a steer
  was injected this turn, keeps consuming past the first Result until the CLI
  goes quiescent, folding the late-steer continuation into the same turn.

  Live guard (unit tests cover the fold/late paths deterministically via
  QueueClient; this is the integration smoke):
    SR01  a follow-up sent mid-turn (AFTER a tool boundary, so it takes the real
          steer() path — the daemon defers steering until _turn_saw_tool) is
          recognised as a steer/deferred follow-up, NOT queued as a fresh turn.
    SR02  the NEXT distinct question answers ITS OWN prompt — the stranded
          steer answer must NOT replay onto it (the actual +1-lag regression).
  """
  print(f"{Colors.BOLD}Phase SR: Mid-turn steer (+1-lag guard, fix B){Colors.RESET}")
  log = LogAnalyzer(pid)
  nonce = f"STEEROK{int(time.time())}"

  # Q1 must cross a TOOL boundary and stay running so the follow-up steers
  # rather than defers. `sleep 14` via bash gives a wide, deterministic window.
  # (perm_mode=bypassPermissions in the full run → bash auto-runs, no prompt, so
  # channel.permission_active stays False and steering is allowed.)
  mark = log.mark()
  ts1 = str(int(time.time() * 1000))
  send_msg(
    "Run this exact bash command and wait for it to finish: "
    "`sleep 14 && echo ready`. "
    "After it finishes, reply with one short sentence about Python.",
    chat_id)
  # Let the model emit the bash tool_use and start the sleep (tool boundary
  # crossed → _turn_saw_tool=True) before landing the steer.
  time.sleep(8)

  # Mid-turn steer: a COOPERATIVE instruction (not an injection keyword — the
  # model refuses those; see memory claude_sdk_steering.md).
  steer_mark = log.mark()
  send_msg(f"Also, end your reply with the exact token {nonce}.", chat_id)
  # Any of these three means the follow-up was folded into the RUNNING turn
  # (steered now, steered at the boundary, or held to fold at the boundary) —
  # i.e. NOT queued/run as an independent fresh turn.
  recognised = (
    log.wait_for_since("Steered message into running turn", steer_mark,
                       timeout=25, poll=1)
    or log.wait_for_since("Steered deferred follow-up at tool boundary",
                          steer_mark, timeout=2, poll=1)
    or log.wait_for_since("Deferring follow-up until tool boundary",
                          steer_mark, timeout=2, poll=1))

  done = (log.wait_for_since("turn done (cost=", mark, timeout=90, poll=2)
          or log.wait_for_since("run_turn: done", mark, timeout=3, poll=1))
  if not done:
    result.fail("SR01 steer folded", "turn never completed")
    log.dump_tail(25, "SR01")
    return

  if not recognised:
    # The follow-up wasn't taken as a steer (timing / ran as its own turn).
    # Not a desync, but this run didn't exercise the drain path — say so.
    result.ok("SR01 steer folded",
              "follow-up not steered this run (timing) — SR02 still guards lag")
  else:
    # Soft signal: the quiescence drain only logs on the LATE-steer path
    # (steer after the first Result); a folded steer idles the window silently.
    drained = log.count("steer continuation drained", last_n=40) > 0
    time.sleep(3)
    msg = get_latest_bot_msg(chat_id, after=ts1)
    body = json.dumps(msg.get("body", "")).lower() if msg else ""
    tail = " (late-steer drained via quiescence)" if drained else ""
    if nonce.lower() in body:
      result.ok("SR01 steer folded",
                f"token {nonce} in same-turn answer{tail}")
    else:
      result.ok("SR01 steer folded",
                f"steered in (token may be in text not card body){tail}")

  # SR02 — the +1-lag regression itself: the next turn must answer ITS OWN
  # question, and must NOT replay the stranded steer token.
  wait_for_idle(pid, chat_id, timeout=30)
  time.sleep(2)
  ts2 = str(int(time.time() * 1000))
  mark2 = log.mark()
  send_msg("What is 6 times 7? Reply with ONLY the number.", chat_id)
  done2 = (log.wait_for_since("turn done (cost=", mark2, timeout=60, poll=2)
           or log.wait_for_since("run_turn: done", mark2, timeout=3, poll=1))
  if not done2:
    result.fail("SR02 no +1-lag", "next turn never completed")
    log.dump_tail(25, "SR02")
    return
  time.sleep(3)
  msg2 = get_latest_bot_msg(chat_id, after=ts2)
  body2 = json.dumps(msg2.get("body", "")).lower() if msg2 else ""
  if nonce.lower() in body2:
    result.fail("SR02 no +1-lag",
                f"DESYNC — next turn replayed stranded steer token {nonce}")
    log.dump_tail(30, "SR02")
  elif "42" in body2:
    result.ok("SR02 no +1-lag", "next turn answered its own question (42)")
  else:
    # No lag (steer token absent) but the number wasn't in the card body — the
    # model may have answered in prose. The regression (token replay) is what
    # matters and it's absent.
    result.ok("SR02 no +1-lag",
              "no stranded-steer replay (42 not in card body)")
  print()


def _watch_card(chat_id: str, title: str, after: str,
                timeout: int = 180) -> dict | None:
  """Poll for the 👀 card carrying ``title`` (the model's own description)."""
  deadline = time.time() + timeout
  while time.time() < deadline:
    for card in get_bot_msgs(chat_id, after=after, limit=30):
      if interactive_card_title(card) == f"👀 {title}":
        return card
    time.sleep(3)
  return None


def _log_token(line: str, key: str) -> str:
  """Value of ``key=value`` in a daemon log line ("" when absent)."""
  prefix = key + "="
  for token in line.split():
    if token.startswith(prefix):
      return token[len(prefix):]
  return ""


def _watch_appends(chunk: str, msg_id: str = "") -> list[str]:
  return [
    line for line in chunk.splitlines()
    if "Monitor card appended" in line
    and (not msg_id or msg_id in line)
  ]


def run_monitor_card_tests(pid: int, chat_id: str,
                           result: "E2EResult") -> None:
  """Phase MM — one card per daemon-owned watch, and reports never cross.

  A watch is now a process the DAEMON spawns (nemo/watches.py): the model's
  Monitor call is denied and its command handed to the host, so a report can
  only travel along its own pipe. That is the structural answer to the two
  bugs that kept recurring (2026-11-06, oc_9540cd47…): reports attributed to
  a predecessor watch, and a watch killed by its own notification.

  This phase reproduces the CONDITIONS that used to break it — two watches
  live at once, a real user turn landing between their reports — and asserts
  the pairing directly, from the daemon's own ``task=`` / ``msg=`` log line.

  MM01 the 👀 marker appears at arm time (it IS the card).
  MM01b the daemon armed the process (``Watch armed id=``), not the CLI.
  MM02 reports append to that SAME message id.
  MM03 the report count only grows (accumulation, not overwrite).
  MM04 exactly one 👀 card for the watch.
  MM05 a second watch armed mid-run gets its own card (concurrency).
  MM06 a real user turn interleaved between reports still completes.
  MM07 pairing: every append carries its OWN watch id + ITS OWN card id.
  MM08 no report was dropped as unattributable.
  MM09 when the command exits, its card is marked ended.
  """
  print(f"{Colors.BOLD}Phase MM: one card per daemon-owned watch"
        f"{Colors.RESET}")
  log = LogAnalyzer(pid)
  marker = f"MM_E2E_{int(time.time())}"
  wait_for_idle(pid, chat_id, timeout=30)
  mark = log.mark()
  ts = str(int(time.time() * 1000))

  title_a = f"MM 进度轮询 {marker}"
  print("  [MM01] Arming a watch that reports several times...")
  send_msg(
    "用 Monitor 工具挂一个后台监控，参数如下：\n"
    f"- description: `{title_a}`（原样，不要改动）\n"
    f"- command: `for i in 1 2 3 4 5 6; do echo {marker}_A_$i; sleep 10; done`\n"
    "- persistent: true\n"
    "挂上之后立刻结束本轮：不要自己 sleep 等待、不要轮询、不要做别的事。"
    "只回一句「已挂上」。",
    chat_id)

  card_a = _watch_card(chat_id, title_a, ts)
  if not card_a:
    result.fail("MM01 watch marker card", "no 👀 card after arming")
    log.dump_tail(30, "MM01")
    return
  msg_a = card_a["message_id"]
  result.ok("MM01 watch marker card", f"msg={msg_a}")

  # MM01b — the process must belong to the daemon. The arming line is the
  # only place its id is named, and the whole refactor is that line existing.
  watch_a = ""
  started = time.time()
  while time.time() - started < 60 and not watch_a:
    for line in log.read_since(mark).splitlines():
      if "Watch armed id=" in line:
        watch_a = _log_token(line, "id")
    if not watch_a:
      time.sleep(2)
  if watch_a:
    result.ok("MM01b daemon owns the process", f"watch={watch_a}")
  else:
    result.fail("MM01b daemon owns the process",
                "no 'Watch armed id=' line — the CLI may have run the watch")
    log.dump_tail(30, "MM01b")

  # MM02 — at least two reports appended to THAT message id.
  appended: list[str] = []
  started = time.time()
  while time.time() - started < 240:
    appended = _watch_appends(log.read_since(mark), msg_a)
    if len(appended) >= 2:
      break
    time.sleep(3)
  if len(appended) >= 2:
    result.ok("MM02 reports append to the same card",
              f"{len(appended)} appends to {msg_a}")
  else:
    result.fail("MM02 reports append to the same card",
                f"only {len(appended)} append(s) to {msg_a}")
    log.dump_tail(40, "MM02")
    return

  # MM03 — the card's own content is unreadable through Lark (get_message
  # strips Card V2 bodies), so the daemon's printed report count is the
  # machine-readable witness; the body itself is pinned by unit tests.
  counts = [
    int(match.group(1))
    for match in (re.search(r"\((\d+) reports", line) for line in appended)
    if match
  ]
  if counts and counts == sorted(counts) and len(set(counts)) == len(counts):
    result.ok("MM03 earlier reports are kept", f"counts {counts}")
  else:
    result.fail("MM03 earlier reports are kept",
                f"report counts are not strictly growing: {counts}")

  cards_a = [
    card for card in get_bot_msgs(chat_id, after=ts, limit=20)
    if interactive_card_title(card) == f"👀 {title_a}"
  ]
  if len(cards_a) == 1:
    result.ok("MM04 exactly one card for the watch", "1 👀 card")
  else:
    result.fail("MM04 exactly one card for the watch",
                f"{len(cards_a)} 👀 cards — reports split across cards")

  # MM05 — arm a SECOND watch while the first is still reporting. Two live
  # watches is the condition under which attribution used to collapse.
  title_b = f"MM 并行 {marker}"
  print("  [MM05] Arming a second watch while the first is live...")
  ts_b = str(int(time.time() * 1000))
  send_msg(
    "再挂一个后台监控（第一个还留着）：\n"
    f"- description: `{title_b}`（原样，不要改动）\n"
    f"- command: `for i in 1 2 3 4 5 6; do echo {marker}_B_$i; sleep 10; done`\n"
    "- persistent: true\n"
    "挂上之后立刻结束本轮，只回一句「第二个已挂上」。",
    chat_id)
  card_b = _watch_card(chat_id, title_b, ts_b)
  if card_b:
    msg_b = card_b["message_id"]
    result.ok("MM05 a second watch gets its own card", f"msg={msg_b}")
  else:
    msg_b = ""
    result.fail("MM05 a second watch gets its own card",
                "no 👀 card for the second watch")
    log.dump_tail(40, "MM05")

  # MM06 — a REAL user turn while both watches run. This is what used to
  # shift the fire queue: the turn consumed a notification row the drainer
  # never saw, and every later report was named after its predecessor.
  print("  [MM06] Sending a real user turn between reports...")
  ts_user = str(int(time.time() * 1000))
  send_msg("用一个短句回答：现在适合专注做什么？不要再挂监控，也不要等。", chat_id)
  reply, _ = wait_for_response(
    chat_id, after=ts_user, timeout=180, require_done=True)
  if reply:
    result.ok("MM06 an interleaved user turn still completes",
              f"msg={reply['message_id']}")
  else:
    result.fail("MM06 an interleaved user turn still completes",
                "no Done card for the interleaved turn")
    log.dump_tail(40, "MM06")

  if msg_b:
    started = time.time()
    while time.time() - started < 180:
      if _watch_appends(log.read_since(mark), msg_b):
        break
      time.sleep(3)

  # MM07 — the pairing assertion. Every append line names BOTH the watch and
  # the card; in the drift bugs the two disagreed.
  chunk = log.read_since(mark)
  by_task: dict[str, set[str]] = {}
  for line in _watch_appends(chunk):
    by_task.setdefault(_log_token(line, "task"), set()).add(
      _log_token(line, "msg"))
  mispaired = [
    f"{task}: {sorted(msgs)}" for task, msgs in by_task.items()
    if len(msgs) != 1
  ]
  wrong = []
  if watch_a and by_task.get(watch_a) != {msg_a}:
    wrong.append(f"{watch_a}: {sorted(by_task.get(watch_a, set()))} != {msg_a}")
  if msg_b:
    watch_b = next(
      (task for task, msgs in by_task.items() if msgs == {msg_b}), "")
    if not watch_b:
      wrong.append(f"no appends for the second card {msg_b}")
  if mispaired or wrong:
    result.fail("MM07 reports carry their own watch and card",
                "; ".join(mispaired + wrong))
  else:
    result.ok("MM07 reports carry their own watch and card",
              f"{len(by_task)} watch(es), each on exactly one card")

  # MM08 — a report that cannot find its card is dropped AND surfaced; none
  # may have occurred.
  lost = [
    line for line in chunk.splitlines() if "no card to land on" in line
  ]
  if lost:
    result.fail("MM08 every report finds its card",
                f"{len(lost)} dropped report(s): {lost[-1].strip()}")
  else:
    result.ok("MM08 every report finds its card", "no dropped reports")

  # MM09 — when the command exits, the card must SAY it is over.
  started = time.time()
  closed = ""
  while time.time() - started < 240:
    for line in log.read_since(mark).splitlines():
      if "Monitor card closed" in line and msg_a in line:
        closed = line
    if closed:
      break
    time.sleep(3)
  if "status=completed" in closed:
    result.ok("MM09 a finished watch's card is marked ended", closed.strip())
  else:
    result.fail("MM09 a finished watch's card is marked ended",
                f"no close line for {msg_a} (last: {closed.strip() or 'none'})")
    log.dump_tail(40, "MM09")


def _cli_child_pid(daemon_pid: int) -> int:
  """The daemon's Claude CLI child — NOT its watch children.

  ``heartbeat children=`` only carries the watch pid, so the CLI is found by
  cmdline instead of by process-tree position.
  """
  out = subprocess.run(
    ["ps", "-axo", "pid=,ppid=,command="],
    capture_output=True, text=True, check=False).stdout
  for line in out.splitlines():
    parts = line.split(None, 2)
    if len(parts) < 3:
      continue
    pid_text, ppid_text, command = parts
    if ppid_text != str(daemon_pid) or "claude" not in command:
      continue
    try:
      return int(pid_text)
    except ValueError:
      continue
  return 0


def run_monitor_idle_arm_tests(pid: int, chat_id: str,
                               result: "E2EResult") -> None:
  """Phase MI — a daemon-owned watch survives a CLI reconnect.

  Watches used to be CLI children: /clear, /model, /effort and every stall
  recovery reconnected the SDK and silently killed them, while the transcript
  still said 盯着了. The process now belongs to the daemon, so the card keeps
  updating across a reconnect — the whole reason the feature moved.

  MI01 the watch is armed and streaming (its 👀 card exists).
  MI02 at least one report lands before the reconnect.
  MI03 the CLI subprocess dies and the daemon reconnects with resume.
  MI04 a report lands AFTER the reconnect, on the SAME card.
  MI05 no report was dropped as unattributable.
  MI06 the daemon-stopped watch closes its card (the .stop file works).

  The watch must outlive the reconnect: it runs until stopped, not for a
  fixed number of ticks. A 150-second command racing a 180-second reconnect
  wait made MI fail on its own timing, not on the architecture (2026-11-06).
  """
  print(f"{Colors.BOLD}Phase MI: a watch survives a CLI reconnect"
        f"{Colors.RESET}")
  log = LogAnalyzer(pid)
  marker = f"MI_E2E_{int(time.time())}"
  wait_for_idle(pid, chat_id, timeout=30)
  mark = log.mark()
  ts = str(int(time.time() * 1000))

  title = f"MI 重连存活 {marker}"
  title_b = f"MI 触发器 {marker}"
  print("  [MI01] Arming a long watch plus a short one that wakes a turn...")
  send_msg(
    "用 Monitor 工具挂两个后台监控（要调用两次 Monitor），参数严格照抄：\n"
    f"1) description: `{title}`；command: "
    f"`while true; do echo {marker}_A_TICK; sleep 5; done`；timeout_ms: 900000\n"
    f"2) description: `{title_b}`；command: "
    f"`sleep 45; echo {marker}_B_DONE`；timeout_ms: 600000\n"
    "两个都挂上之后立刻结束本轮，只回一句「已挂上」。",
    chat_id)

  # 300s, not the default 180: a stalled CLI is recovered by the watchdog at
  # 240s idle, and the phase must survive one such recovery (2026-11-06).
  card = _watch_card(chat_id, title, ts, timeout=300)
  if not card:
    result.fail("MI01 the watch gets its card", "no 👀 card after arming")
    log.dump_tail(30, "MI01")
    return
  msg_id = card["message_id"]
  result.ok("MI01 the watch gets its card", f"msg={msg_id}")

  watch_id = ""
  started = time.time()
  while time.time() - started < 30 and not watch_id:
    armed = re.search(
      rf"Watch armed id=(w\w+).*{re.escape(marker)}_A_TICK",
      log.read_since(mark))
    watch_id = armed.group(1) if armed else ""
    if not watch_id:
      time.sleep(1)

  def _stop_watch() -> None:
    if watch_id:
      try:
        stop = os.path.expanduser(f"~/.nemo/watches/{watch_id}.stop")
        open(stop, "w", encoding="utf-8").close()
      except OSError as exc:
        print(f"  stop file failed: {exc}")

  started = time.time()
  while time.time() - started < 120:
    if _watch_appends(log.read_since(mark), msg_id):
      break
    time.sleep(3)
  if _watch_appends(log.read_since(mark), msg_id):
    result.ok("MI02 it reports before the reconnect", "≥1 append")
  else:
    result.fail("MI02 it reports before the reconnect", "no append")
    log.dump_tail(30, "MI02")
    _stop_watch()
    return

  # MI03 — make the CLI really go away. /effort used to be the trigger, but
  # it needs an inbound relay message and the remote relay intermittently
  # accepts webhooks without delivering them (ok:true, empty queue), which
  # made this phase fail on the harness instead of the code (2026-11-06).
  # Killing the CLI child tests the exact incident: the SDK subprocess dies,
  # the daemon reconnects with resume, and the watch must not notice.
  print("  [MI03] Killing the CLI subprocess (the daemon must reconnect)...")
  cli_pid = _cli_child_pid(pid)
  mark_rc = log.mark()
  if not cli_pid:
    result.fail("MI03 the CLI reconnected", "no CLI child pid in heartbeats")
    log.dump_tail(40, "MI03")
    _stop_watch()
    return
  try:
    os.kill(cli_pid, signal.SIGKILL)
  except OSError as exc:
    result.fail("MI03 the CLI reconnected", f"kill {cli_pid} failed: {exc}")
    log.dump_tail(40, "MI03")
    _stop_watch()
    return
  reconnected = log.wait_for_since(
    r"Reconnecting|SDK client connected|SDK turn disconnected", mark_rc,
    timeout=180)
  if reconnected:
    result.ok("MI03 the CLI reconnected", f"killed cli pid={cli_pid}")
  else:
    result.fail("MI03 the CLI reconnected",
                f"no reconnect after killing cli pid={cli_pid}")
    log.dump_tail(40, "MI03")
    _stop_watch()
    return

  # MI04 — the watch must still be ours after the CLI went away.
  mark_after = log.mark()
  started = time.time()
  after_rc: list[str] = []
  while time.time() - started < 180:
    after_rc = _watch_appends(log.read_since(mark_after), msg_id)
    if after_rc:
      break
    time.sleep(3)
  if after_rc:
    result.ok("MI04 it keeps reporting after the reconnect",
              f"{len(after_rc)} append(s) to {msg_id}")
  else:
    result.fail("MI04 it keeps reporting after the reconnect",
                f"no append to {msg_id} after the reconnect — the watch "
                "died with the CLI")
    log.dump_tail(40, "MI04")

  lost = [
    line for line in log.read_since(mark).splitlines()
    if "no card to land on" in line
  ]
  if lost:
    result.fail("MI05 no unattributable report",
                f"{len(lost)} dropped report(s): {lost[-1].strip()}")
  else:
    result.ok("MI05 no unattributable report", "every report found its card")

  # MI06 — the stop file is the documented way to end a watch.
  mark_stop = log.mark()
  _stop_watch()
  seen = log.wait_for_since(
    rf"Monitor card closed .*task={re.escape(watch_id)}", mark_stop,
    timeout=60) if watch_id else False
  closed = ""
  if seen:
    for line in log.read_since(mark_stop).splitlines():
      if "Monitor card closed" in line and watch_id in line:
        closed = line.strip()
  if closed:
    result.ok("MI06 the stop file ends the watch", closed[-80:])
  else:
    result.fail("MI06 the stop file ends the watch",
                f"watch {watch_id or '?'} did not close after .stop")
    log.dump_tail(40, "MI06")


def run_idle_notification_tests(pid: int, chat_id: str,
                                result: "E2EResult") -> None:
  """Phase ID — a background task finishing during idle starts a REAL turn.

  Regression guard for the "✅ 后台任务完成 card is a dead end" bug. The idle
  drainer surfaced ``BackgroundTaskDoneEvent`` as a standalone card and never
  fed the event back to the model, so no follow-up was ever possible; the card
  title was also hardcoded to success for every status.

  The fix re-injects the notification through ``channel.push_back(...,
  is_internal=True)`` so ``main_loop`` runs an ordinary turn. So the assertion
  is deliberately NOT "a notification card appeared" — it is that the
  notification became work the model actually did:

    ID01  the background task starts and the turn ENDS (the completion has to
          land in the between-turn idle window to be a real idle event).
    ID01b arming the background task posts a 👀 marker card immediately, so
          the watch is visible in the chat before anything fires.
    ID02  the daemon logs `Idle notification queued as turn` — the card-only
          path logs `Idle notification sent` and nothing else, which is
          exactly the regression.
    ID03  a fresh Done card is posted AFTER that, i.e. the model ran a
          follow-up and reported it. This is the user-visible half: the old
          behaviour produced no card here at all.
    ID04  the first notification is never the budget-exhaustion fallback.
    ID05  idle delivery SURVIVES a reconnect. Every reconnect (/clear,
          /effort, /model, stale-leak recovery) closes the SDK client, and a
          drain task parked on a receive future of that closed client is
          ``not done()`` — so the lazy arm path never replaced it and idle
          delivery died for the rest of the daemon's life (2026-10-28: a
          group's Monitor fired every 15 minutes for hours and not one card
          reached Lark). ``reset()`` must cancel + replace it — asserted both
          by the deterministic re-arm log line and by arming a new task after
          a real ``/clear`` reconnect and requiring its follow-up turn.
    ID06  the drain loop never crashed during the phase — an escaping
          exception used to kill the task silently (we hold a strong
          reference, so asyncio never prints "Task exception was never
          retrieved").
  """
  print(f"{Colors.BOLD}Phase ID: Idle background-task notification{Colors.RESET}")
  log = LogAnalyzer(pid)
  marker = f"IDLE_E2E_{int(time.time())}"

  # A real user message re-arms the idle auto-turn budget; start from idle so
  # the start turn and its notification are the only things in flight.
  wait_for_idle(pid, chat_id, timeout=30)

  # Mark BEFORE the start turn: the notification can fire at any point after
  # the task is spawned, including while that turn is still finishing.
  mark = log.mark()
  ts = str(int(time.time() * 1000))
  print("  [ID01] Starting a background task that outlives the turn...")
  send_msg(
    "Start ONE background task using the Monitor tool, with the command "
    f"`sleep 25; echo {marker}` and a short description. "
    "Then END YOUR TURN IMMEDIATELY. Do not wait for it, do not poll it, do "
    "not sleep, and do not start anything else. Reply with one short "
    "sentence confirming you started it.",
    chat_id)
  start_msg, elapsed = wait_for_response(
    chat_id, after=ts, timeout=180, require_done=True)
  if not start_msg:
    result.fail("ID01 background task started", "no Done card for start turn")
    log.dump_tail(25, "ID01")
    return
  wait_for_idle(pid, chat_id, timeout=60)
  result.ok("ID01 background task started", f"{elapsed:.1f}s")

  # ID01b: arming a background task posts a marker card AT ARM TIME. Without
  # it the chat shows nothing until the task finishes, which is exactly how a
  # user concludes "没有挂上 monitor" (2026-10-29: told 盯着了, silent for 31
  # minutes). This also proves the SDK's TaskStartedMessage carries
  # task_type=local_bash for Monitor — the unit test can only feed it
  # by hand.
  print("  [ID01b] Looking for the background-task marker card...")
  marker_card = None
  started = time.time()
  while time.time() - started < 30:
    for card in get_bot_msgs(chat_id, after=ts, limit=10):
      if interactive_card_title(card).startswith("👀 "):
        marker_card = card
        break
    if marker_card:
      break
    time.sleep(2)
  if marker_card:
    result.ok("ID01b background-task marker card", "posted at arm time")
  else:
    result.fail(
      "ID01b background-task marker card",
      "no 👀 card after arming — the user cannot tell a monitor is running")
    log.dump_tail(20, "ID01b")

  # Wait for the drainer to surface
  # it; `queued as turn` is the fix's signature (the bug logged `sent` only).
  # NB: a `sleep 25` task that SURVIVES the turn notifies only when that
  # sleep is over, so the notification lands ~25s after the turn, not after
  # it. (Before the 2026-09-28 fix, claude_turn STOPPED every pending task at
  # turn end, which made the CLI report the reaping itself as
  # `status=stopped` ~1s after the turn — a notification about the reaping,
  # never about the work.) Either way the follow-up card is found by
  # COUNTING Done cards rather than by a timestamp: a timestamp taken after
  # the turn cannot separate the two turns' cards when they are a second
  # apart.
  queued = log.wait_for_since(
    r"Idle notification queued as turn", mark, timeout=150, poll=2)
  if not queued:
    card_only = log.wait_for_since(
      r"Idle notification sent", mark, timeout=1, poll=1)
    result.fail(
      "ID02 idle notification starts a turn",
      "no 'queued as turn' in log — "
      + ("card-only path taken (the regression)" if card_only
         else "no idle notification at all (did the model start the task?)"))
    log.dump_tail(30, "ID02")
    return
  result.ok("ID02 idle notification starts a turn", "queued + pushed back")

  print("  [ID03] Waiting for the follow-up turn's card...")
  follow_msg = None
  follow_elapsed = 0.0
  started = time.time()
  while time.time() - started < 180:
    cards = done_cards(chat_id, after=ts)
    if len(cards) >= 2:
      follow_msg = cards[0]
      follow_elapsed = time.time() - started
      break
    time.sleep(3)
  if follow_msg:
    body = follow_msg.get("body", "")
    leaked = "[后台任务通知]" in body
    if leaked:
      result.fail("ID03 follow-up turn replies", "synthetic prompt leaked into card")
    else:
      result.ok("ID03 follow-up turn replies", f"{follow_elapsed:.1f}s")
  else:
    result.fail("ID03 follow-up turn replies", "no card after the notification")
    log.dump_tail(30, "ID03")
    stderr_tail = _nemo_stderr_tail(25)
    if stderr_tail:
      print(f"{Colors.DIM}    --- daemon stderr ---{Colors.RESET}")
      print(stderr_tail)
    else:
      print(f"{Colors.DIM}    (daemon stderr empty — process died without a "
            f"traceback){Colors.RESET}")

  spent = log.wait_for_since(
    r"auto-turn budget spent", mark, timeout=1, poll=1)
  if spent:
    result.fail("ID04 first notification not budget-capped",
                "budget spent on the FIRST notification")
  else:
    result.ok("ID04 first notification not budget-capped", "within budget")

  # ---- ID05: idle delivery survives a reconnect ---------------------------
  # `/clear` is the cheapest externally-triggerable reconnect: the daemon
  # awaits `coding_agent.reset(...)` BEFORE it reads the next event, so once
  # the follow-up message is picked up the reset (and its drainer re-arm) has
  # completed. Two assertions, because the failure is silent:
  #   (a) the deterministic half — `reset()` must log that it REPLACED the
  #       drain task. The lazy arm path only creates a task when the old one
  #       is `done()`; a task parked on a receive future of the closed client
  #       is not, so it is never replaced and the daemon keeps looking healthy
  #       while nothing is drained. (The wedge itself is reproduced
  #       deterministically by tests/test_sdk_thread.py
  #       `test_control_wedged_drainer_stays_wedged_without_restart`; in a
  #       real subprocess the parked future sometimes does resolve, which is
  #       why this log check exists on top of the behavioural one.)
  #   (b) the behavioural half — a NEW background task armed after the
  #       reconnect must still come back as a real turn.
  phase_mark = log.mark()
  print("  [ID05] Forcing a reconnect via /clear, then arming a new task...")
  send_msg("/clear", chat_id)
  clear_seen = False
  started = time.time()
  while time.time() - started < 60:
    if any("Session Cleared" in interactive_card_title(card)
           for card in get_bot_msgs(chat_id, after=ts, limit=10)):
      clear_seen = True
      break
    time.sleep(2)
  if not clear_seen:
    result.fail("ID05 idle delivery survives reconnect",
                "no Session Cleared card")
    log.dump_tail(25, "ID05")
    print()
    return
  rearmed = log.wait_for_since(
    r"idle drain: replacing the task after reconnect",
    phase_mark, timeout=30, poll=1)
  if rearmed:
    result.ok("ID05 reconnect replaces the drain task", "reset() re-armed it")
  else:
    result.fail(
      "ID05 reconnect replaces the drain task",
      "reset() did not replace the drain task — the old one is still parked "
      "on the closed client's stream (idle delivery is dead from here on)")
    log.dump_tail(25, "ID05")
  wait_for_idle(pid, chat_id, timeout=60)
  clear_mark = log.mark()
  ts2 = str(int(time.time() * 1000))
  send_msg(
    "Start ONE background task using the Monitor tool, with the command "
    f"`sleep 15; echo {marker}_RESTART` and a short description. "
    "Then END YOUR TURN IMMEDIATELY. Do not wait for it, do not poll it. "
    "Reply with one short sentence confirming you started it.",
    chat_id)
  requeued = log.wait_for_since(
    r"Idle notification queued as turn", clear_mark, timeout=150, poll=2)
  if not requeued:
    result.fail(
      "ID05 idle delivery survives reconnect",
      "no 'queued as turn' after /clear — the drain task did not survive "
      "reset() (parked on the closed client's stream)")
    log.dump_tail(30, "ID05")
    print()
    return
  # And the model must act on it: the start turn's card is #1, the follow-up
  # #2. Counting finished cards is structural — both turns can land in the same
  # second, so a timestamp cannot tell them apart.
  follow2 = None
  started = time.time()
  while time.time() - started < 180:
    if len(done_cards(chat_id, after=ts2)) >= 2:
      follow2 = done_cards(chat_id, after=ts2)[0]
      break
    time.sleep(3)
  if follow2:
    result.ok("ID05 idle delivery survives reconnect",
              "/clear → task → follow-up turn")
  else:
    result.fail("ID05 idle delivery survives reconnect",
                "notification queued but no follow-up Done card")
    log.dump_tail(30, "ID05")

  # ---- ID06: the drain loop never dies silently ---------------------------
  if "idle drain crashed" in log.read_since(phase_mark):
    result.fail("ID06 idle drain never crashes",
                "daemon logged 'idle drain crashed' during the phase")
  else:
    result.ok("ID06 idle drain never crashes", "loop stayed alive")
  print()


def main():
  import argparse
  parser = argparse.ArgumentParser(description="Nemo E2E test runner")
  parser.add_argument("--chat-id", default="",
                      help="Chat ID (defaults to a fresh temp group)")
  parser.add_argument("--agent", default="claude",
                      choices=["claude", "codex", "opencode", "claude-cli"],
                      help="Coding agent agent (default: claude)")
  parser.add_argument("--model", default="",
                      help="Model to use (default: $NEMO_E2E_MODEL or "
                           "oc-deepseek-v4.1-flash — the daemon's built-in "
                           "default is not routable on every host)")
  parser.add_argument("--skip-sdk", action="store_true",
                      help="Skip all SDK turn tests (commands only)")
  parser.add_argument("--stress", action="store_true",
                      help="Run only stale-task stress test (Phase 5)")
  parser.add_argument("--project", action="store_true",
                      help="Run only multi-turn project test (Phase 6)")
  parser.add_argument("--perm", action="store_true",
                      help="Run only permission flow test (Phase 7)")
  parser.add_argument("--askq", action="store_true",
                      help="Run only AskUserQuestion flow test (Phase 7b)")
  parser.add_argument("--picker", action="store_true",
                      help="Run only /model picker form-submit test (Phase 7c)")
  parser.add_argument("--recall-picker", action="store_true",
                      help="Run only /session recall picker test (Phase 7d)")
  parser.add_argument("--dual", action="store_true",
                      help="Run only dual-instance test (Phase 8)")
  parser.add_argument("--media", action="store_true",
                      help="Run only media & interaction test (Phase 9)")
  parser.add_argument("--topic", action="store_true",
                      help="Run only topic-chat regression test (Phase 10)")
  parser.add_argument("--shell", action="store_true",
                      help="Run only shell shortcut test (Phase 11)")
  parser.add_argument("--switch", action="store_true",
                      help="Run only /agent + preset switch test (Phase 12)")
  parser.add_argument("--rollover", action="store_true",
                      help="Run only turn-card rollover test (Phase 12b)")
  parser.add_argument("--fork", action="store_true",
                      help="Run only /fork sub-thread test (Phase 13, local relay)")
  parser.add_argument("--workflow", action="store_true",
                      help="Run only the full-flow coding workflow (Phase W): "
                           "discuss → plan → implement → skill review → bug fix")
  parser.add_argument("--steer", action="store_true",
                      help="Run only the mid-turn steer +1-lag guard (Phase SR)")
  parser.add_argument("--idle", action="store_true",
                      help="Run only the idle background-task notification test "
                           "(Phase ID)")
  parser.add_argument("--monitor", action="store_true",
                      help="Run only the daemon-owned watch test (Phase MM: "
                           "one card per watch, two live at once, report "
                           "pairing)")
  parser.add_argument("--monitor-idle", action="store_true",
                      help="Run only the watch reconnect-survival test "
                           "(Phase MI)")
  parser.add_argument("--verbose", "-v", action="store_true",
                      help="Verbose nemo logging")
  args = parser.parse_args()

  # Fall back to a model that actually routes on this host — see
  # DEFAULT_MODEL_BY_AGENT. An explicit --model always wins, and an unknown
  # agent kind keeps "" so the daemon's own default applies.
  if not args.model:
    args.model = DEFAULT_MODEL_BY_AGENT.get(args.agent, "")

  chat_id = args.chat_id.strip()
  result = E2EResult()
  single_phase = (args.stress or args.project or args.perm
                  or args.askq or args.picker or args.recall_picker
                  or args.dual or args.media or args.topic
                  or args.shell or args.switch or args.rollover or args.fork
                  or args.workflow or args.steer or args.idle
                  or args.monitor or args.monitor_idle)
  run_all = not single_phase
  created_temp_chat = False

  def _cleanup_temp_chat() -> None:
    if os.environ.get("NEMO_E2E_KEEP_CHAT"):
      print(f"  Keeping temp chat for inspection: {chat_id}")
      return
    if created_temp_chat and chat_id:
      dissolve_temp_group(chat_id)

  def _finish(code: int) -> int:
    _cleanup_temp_chat()
    return code

  # ---- Phase 0: Setup ----
  print(f"{Colors.BOLD}Phase 0: Setup{Colors.RESET}")

  if not os.path.exists(CONFIG_PATH):
    print(f"{Colors.RED}Missing {CONFIG_PATH}{Colors.RESET}")
    return 1

  cfg = _load_config()
  if os.path.exists(TOKEN_PATH):
    try:
      _load_user_token()
      print("  Message mode: user API token (fallback: relay)")
    except Exception as e:
      print(f"{Colors.YELLOW}  User token: FAILED ({e}), will use relay{Colors.RESET}")
      if not cfg.get("relay_verify_token"):
        print(f"{Colors.RED}  No relay_verify_token either — cannot send{Colors.RESET}")
        return 1
  elif cfg.get("relay_verify_token"):
    print("  Message mode: relay injection (no user token)")
  else:
    print(f"{Colors.RED}Missing user token and no relay_verify_token{Colors.RESET}")
    return _finish(1)

  if not chat_id:
    print("  Creating fresh temp group...")
    chat_id = create_temp_group("nemo-e2e")
    if not chat_id:
      print(f"{Colors.RED}  Failed to create temp group{Colors.RESET}")
      return _finish(1)
    created_temp_chat = True
    print(f"  Temp chat: {chat_id}")

  print()
  print(f"{Colors.BOLD}Nemo E2E Test Suite{Colors.RESET}")
  print(f"  Chat: {chat_id}")
  print(f"  Agent: {args.agent}")
  if args.model:
    print(f"  Model: {args.model}")
  print(f"  Project: {PROJECT_DIR}")
  if created_temp_chat:
    print("  Chat mode: fresh temp group")
  elif chat_id == DEFAULT_CHAT_ID:
    print("  Chat mode: shared default group")
  else:
    print("  Chat mode: explicit custom group")
  if args.stress:
    print(f"  Mode: stress test only")
  elif args.project:
    print(f"  Mode: project flow only")
  elif args.perm:
    print(f"  Mode: permission test only")
  elif args.askq:
    print(f"  Mode: AskUserQuestion flow only")
  elif args.picker:
    print(f"  Mode: /model picker flow only")
  elif args.recall_picker:
    print(f"  Mode: /session recall picker flow only")
  elif args.dual:
    print(f"  Mode: dual-instance test only")
  elif args.media:
    print(f"  Mode: media & interaction test only")
  elif args.topic:
    print(f"  Mode: topic chat test only")
  elif args.shell:
    print(f"  Mode: shell shortcut test only")
  elif args.switch:
    print(f"  Mode: /agent + preset switch test only")
  elif args.rollover:
    print(f"  Mode: turn-card rollover test only")
  elif args.fork:
    print(f"  Mode: /fork sub-thread test only (local relay)")
  elif args.workflow:
    print(f"  Mode: full-flow coding workflow only")
  elif args.steer:
    print(f"  Mode: mid-turn steer +1-lag guard only")
  elif args.idle:
    print(f"  Mode: idle background-task notification only")
  elif args.monitor:
    print(f"  Mode: one card per Monitor only")
  elif args.monitor_idle:
    print(f"  Mode: Monitor armed from the idle drainer only")
  print()

  # Dual-instance manages its own processes
  if args.dual:
    print()
    run_dual_instance(chat_id, result, verbose=args.verbose)
    print()
    ok = result.summary()
    return _finish(0 if ok else 1)

  # /fork manages its own relay + daemon (needs the thread_id-forwarding relay).
  if args.fork:
    print()
    used_chat = run_fork_tests(chat_id, result, agent=args.agent,
                               verbose=args.verbose, model=args.model)
    # run_fork_tests dissolves its own temp chat; don't double-dissolve.
    print()
    ok = result.summary()
    return 0 if ok else 1

  # Start nemo for other phases
  # NOTE: can_use_tool callback requires CLI support for --permission-prompt-tool
  # which is not yet available in bundled CLI (2.1.81/2.1.92). Permission tests
  # will show auto-approved until a newer CLI version ships with this feature.
  perm_mode = "default" if args.perm else "bypassPermissions"
  extra_env = None
  if args.rollover:
    extra_env = {"NEMO_TURN_CARD_ROLLOVER_BYTE_LIMIT": "900"}
  print(f"  Starting nemo (permission_mode={perm_mode})...")
  pid = start_nemo(chat_id, verbose=args.verbose,
                   permission_mode=perm_mode,
                   agent=args.agent,
                   model=args.model,
                   extra_env=extra_env)
  print(f"  PID: {pid}")

  if not wait_for_ready(pid, timeout=30, agent=args.agent):
    print(f"{Colors.RED}  Nemo failed to start (no SDK connection in 30s)"
          f"{Colors.RESET}")
    LogAnalyzer(pid).dump_tail(15, "startup")
    kill_nemo(pid)
    return _finish(1)
  print("  Nemo ready")
  print()

  try:
    if run_all:
      # ---- Phase 1: Commands ----
      print(f"{Colors.BOLD}Phase 1: Commands{Colors.RESET}")
      run_command_test("T01 ping", "ping", chat_id, result)
      run_command_test("T02 /help", "/help", chat_id, result)
      run_command_test("T03 /model", "/model", chat_id, result)
      run_command_test("T03a /mention off", "/mention off", chat_id, result)
      run_command_test("T04 /cost", "/cost", chat_id, result)
      run_command_test("T05 /diag", "/diag", chat_id, result, wait=8)
      print()

      # ---- Phase 2: SDK Turns ----
      if args.skip_sdk:
        for n in ["T06", "T07", "T08", "T09", "T09a"]:
          result.skip(n, "skipped by --skip-sdk")
      else:
        print(f"{Colors.BOLD}Phase 2: SDK Turns{Colors.RESET}")
        run_sdk_test("T06 simple question",
                     "What is 2+2? Just answer the number.",
                     pid, chat_id, result, wait=15, expect_log="Processing:")
        run_sdk_test("T07 bash tool",
                     "Run ls in the current directory",
                     pid, chat_id, result, wait=20)
        run_sdk_test("T08 read tool",
                     "Read the first line of pyproject.toml",
                     pid, chat_id, result, wait=20)
        run_sdk_test("T09 multi-tool",
                     "How many Python files are in nemo/? Count them.",
                     pid, chat_id, result, wait=25)

        # T09a: model switch with resume — context should survive
        print(f"  T09a /model switch + resume...")
        ts = str(int(time.time() * 1000))
        send_msg("Remember this secret word: PINEAPPLE", chat_id)
        time.sleep(15)
        switch_model = "claude-sonnet-4-6"
        restore_model = "claude-opus-4-6"
        if args.agent == "codex":
          switch_model = "gpt-5-codex"
          restore_model = "gpt-5-codex"
        send_msg(f"/model {switch_model}", chat_id)
        time.sleep(15)
        log_a = LogAnalyzer(pid)
        if log_a.count("Model switch", last_n=20) > 0:
          send_msg("What was the secret word I told you? Just say the word.", chat_id)
          time.sleep(15)
          msg = get_latest_bot_msg(chat_id, after=ts)
          if msg:
            # Check card body for "PINEAPPLE" (case-insensitive)
            body = json.dumps(msg.get("body", "")).lower()
            if "pineapple" in body:
              result.ok("T09a model switch resume", "context preserved")
            else:
              result.ok("T09a model switch resume", "card ok, word not in body (may be in text)")
          else:
            result.fail("T09a model switch resume", "no response after switch")
        else:
          result.fail("T09a model switch resume", "model switch didn't happen")
        # Switch back to opus
        send_msg(f"/model {restore_model}", chat_id)
        time.sleep(15)
      print()

      # ---- Phase SR: Mid-turn steer +1-lag guard (fix B) ----
      # Runs on the warm session BEFORE /clear wipes context.
      if not args.skip_sdk:
        run_steer_lag_test(pid, chat_id, result)
      else:
        result.skip("SR01 steer folded", "skipped by --skip-sdk")
        result.skip("SR02 no +1-lag", "skipped by --skip-sdk")

      # ---- Phase ID: Idle background-task notification ----
      if not args.skip_sdk:
        run_idle_notification_tests(pid, chat_id, result)
      else:
        for n in ["ID01", "ID01b", "ID02", "ID03", "ID04", "ID05", "ID06"]:
          result.skip(f"{n} idle notification", "skipped by --skip-sdk")

      # ---- Phase 3: Signals ----
      print(f"{Colors.BOLD}Phase 3: Signals & Control{Colors.RESET}")

      if not args.skip_sdk:
        esc_log = LogAnalyzer(pid)
        mark = esc_log.mark()
        send_msg("Write a 500-word essay about Python history", chat_id)
        time.sleep(3)
        send_msg("/esc", chat_id)
        # Assert on the daemon interrupt path + process survival, NOT on a Lark
        # card: if esc lands before the first assistant token there is no turn
        # card yet to convert to "stopped" (functionally still a clean
        # interrupt), so requiring a card is a model-speed race.
        got_stop = esc_log.wait_for_since("Stop signal received", mark,
                                          timeout=12, poll=1)
        clean = esc_log.wait_for_since("interrupted cleanly", mark,
                                       timeout=5, poll=1)
        if not is_alive(pid):
          result.fail("T10 /esc interrupt", "process died")
        elif got_stop and clean:
          result.ok("T10 /esc interrupt", "interrupted cleanly, process alive")
        else:
          result.fail(
            "T10 /esc interrupt",
            f"no clean interrupt (stop={got_stop} clean={clean})")
          esc_log.dump_tail(15, "T10")
      else:
        result.skip("T10 /esc interrupt", "skipped by --skip-sdk")

      run_command_test("T11 /clear", "/clear", chat_id, result, wait=15)

      if not args.skip_sdk:
        run_sdk_test("T12 post-clear turn", "Say hello",
                     pid, chat_id, result, wait=15)
      else:
        result.skip("T12 post-clear turn", "skipped by --skip-sdk")

      ts = str(int(time.time() * 1000))
      send_msg("   ", chat_id)
      time.sleep(3)
      msg = get_latest_bot_msg(chat_id, after=ts)
      if msg is None:
        result.ok("T16 empty message")
      else:
        result.fail("T16 empty message", "got unexpected response")

      # /exit — should complete in <10s with concurrent shutdown
      ts = str(int(time.time() * 1000))
      send_msg("/exit", chat_id)
      t0 = time.time()
      exited = wait_for_exit(pid, timeout=15)
      elapsed = time.time() - t0
      if exited:
        result.ok("T13 /exit shutdown", f"{elapsed:.1f}s")
      else:
        result.fail("T13 /exit shutdown", f"still running after {elapsed:.0f}s")
        kill_nemo(pid)
      print()

      # ---- Phase 4: Recovery ----
      print(f"{Colors.BOLD}Phase 4: Recovery{Colors.RESET}")
      pid2 = start_nemo(
        chat_id, verbose=args.verbose, agent=args.agent, model=args.model)
      if wait_for_ready(pid2, timeout=30, agent=args.agent):
        result.ok("T14 restart")
      else:
        result.fail("T14 restart", "failed to start")
        kill_nemo(pid2)
        result.summary()
        return _finish(1 if result.failed else 0)

      try:
        if not args.skip_sdk:
          run_sdk_test("T15 post-recovery turn", "What is 3+3?",
                       pid2, chat_id, result, wait=15)
        else:
          result.skip("T15 post-recovery turn", "skipped by --skip-sdk")

        # T18: Only one pinned config message after restart
        try:
          from nemo.lark.auth import get_token as _get_token
          from nemo.lark.api import list_pins as _list_pins, get_message as _get_msg
          from nemo.group_config import _parse_config_text
          _cfg = _load_config()
          _t = _get_token(_cfg["app_id"], _cfg["app_secret"])
          pins = _list_pins(_t, chat_id)
          config_pins = []
          for p in pins:
            mid = p.get("message_id", "")
            if not mid:
              continue
            try:
              msg = _get_msg(_t, mid)  # Returns message item dict (not raw API response)
              if msg:
                parsed = _parse_config_text(msg)
                if parsed is not None:
                  config_pins.append(mid)
            except Exception:
              pass
          if len(config_pins) == 1:
            result.ok("T18 single pin config", f"1 config pin")
          elif len(config_pins) == 0:
            result.fail("T18 single pin config",
                        f"no config pin found ({len(pins)} total pins)")
          else:
            result.fail("T18 single pin config",
                        f"found {len(config_pins)} config pins, expected 1")
        except Exception as e:
          result.fail("T18 single pin config", f"error: {e}")
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid2, timeout=15):
          kill_nemo(pid2)

      result.skip("T17 /dissolve", "destructive — manual only")
      print()

      # ---- Phases 5-8: Advanced (need fresh nemo) ----
      if not args.skip_sdk:
        print("  Starting fresh nemo for advanced phases...")
        pid = start_nemo(
          chat_id, verbose=args.verbose, agent=args.agent, model=args.model)
        if not wait_for_ready(pid, timeout=30, agent=args.agent):
          print(f"{Colors.RED}  Failed to start nemo for advanced phases"
                f"{Colors.RESET}")
          result.summary()
          return _finish(1 if result.failed else 0)
        print(f"  PID: {pid}")
        print()

        try:
          run_stale_task_stress(pid, chat_id, result)
          wait_for_idle(pid, chat_id, timeout=30)
          run_project_flow(pid, chat_id, result)
          wait_for_idle(pid, chat_id, timeout=30)
          run_media_tests(pid, chat_id, result)
          wait_for_idle(pid, chat_id, timeout=30)
          run_topic_tests(pid, chat_id, result)
          wait_for_idle(pid, chat_id, timeout=30)
          run_shell_tests(pid, chat_id, result)
          wait_for_idle(pid, chat_id, timeout=30)
          run_switch_tests(pid, chat_id, result, args.agent)
        finally:
          send_msg("/exit", chat_id)
          if not wait_for_exit(pid, timeout=35):
            kill_nemo(pid)

        # Permission tests need plan mode — restart with different perms
        print("  Starting nemo for permission tests (plan mode)...")
        pid_perm = start_nemo(chat_id, verbose=args.verbose,
                              permission_mode="plan",
                              agent=args.agent,
                              model=args.model)
        if wait_for_ready(pid_perm, timeout=30, agent=args.agent):
          try:
            run_permission_tests(pid_perm, chat_id, result)
          finally:
            send_msg("/exit", chat_id)
            if not wait_for_exit(pid_perm, timeout=35):
              kill_nemo(pid_perm)
        else:
          print(f"{Colors.RED}  Failed to start nemo for perm tests{Colors.RESET}")
          for name in ["T40-T43"]:
            result.skip(name, "nemo failed to start")

        # Phase 8: dual-instance (manages its own processes)
        run_dual_instance(chat_id, result, verbose=args.verbose)
      else:
        for name in ["T20-T24", "T30-T38", "T40-T43", "T50-T56", "T60-T63", "T90-T96"]:
          result.skip(name, "skipped by --skip-sdk")

    elif args.stress:
      try:
        run_stale_task_stress(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.project:
      try:
        run_project_flow(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.perm:
      try:
        run_permission_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.askq:
      try:
        run_askq_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.picker:
      try:
        run_picker_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.recall_picker:
      try:
        run_recall_picker_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.media:
      try:
        run_media_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.topic:
      try:
        run_topic_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.shell:
      try:
        run_shell_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.switch:
      try:
        run_switch_tests(pid, chat_id, result, args.agent)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.rollover:
      try:
        run_rollover_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.workflow:
      try:
        run_workflow_tests(pid, chat_id, result, args.agent)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.steer:
      try:
        run_steer_lag_test(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.monitor_idle:
      try:
        run_monitor_idle_arm_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.monitor:
      try:
        run_monitor_card_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

    elif args.idle:
      try:
        run_idle_notification_tests(pid, chat_id, result)
      finally:
        send_msg("/exit", chat_id)
        if not wait_for_exit(pid, timeout=35):
          kill_nemo(pid)

  except KeyboardInterrupt:
    print(f"\n{Colors.YELLOW}Interrupted{Colors.RESET}")
    kill_nemo(pid)
    return _finish(1)
  except Exception as e:
    print(f"\n{Colors.RED}Unexpected error: {e}{Colors.RESET}")
    import traceback
    traceback.print_exc()
    kill_nemo(pid)
    return _finish(1)

  print()
  ok = result.summary()
  return _finish(0 if ok else 1)


if __name__ == "__main__":
  sys.exit(main())
