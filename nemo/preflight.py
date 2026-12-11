"""Preflight checks — verify configuration before starting."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Literal

log = logging.getLogger(__name__)

#: Outcome of the CardKit capability probe (CARDKIT_PLAN.md §2.4 G4, §5.2).
#: - "ok":      cardkit:card:write is authorized; entity ops may be used
#: - "missing": the scope is not granted to this app (Lark error 99991672)
#: - "unknown": could not tell (network failure, unexpected code/body)
CardKitCapability = Literal["ok", "missing", "unknown"]

# Lark checks scopes BEFORE resolving the card entity, so a card_id that
# cannot exist answers the probe without creating anything:
#   scope missing -> 99991672 (Access denied ... [cardkit:card:write])
#   scope granted -> 200740   (The card entity does not exist)
# Verified live 2026-12-11 (Phase 0 spike); 19 zeros matches the shape of
# real card_ids so the request is syntactically valid either way.
_PROBE_CARD_ID = "0000000000000000000"
_SCOPE_MISSING_CODE = 99991672
_ENTITY_ABSENT_CODE = 200740

#: The capability probed at startup by ``announce_cardkit_capability``.
#: ``None`` means "not probed yet" — ``cardkit_ready`` then stays False, so
#: a missed announce degrades to the legacy transport instead of guessing
#: (CARDKIT_PLAN.md §5.2). The probe runs ONCE at startup: it is a network
#: round-trip and must never sit on a turn's hot path.
_cached_capability: CardKitCapability | None = None
_cached_detail: str = ""


def run_preflight(credentials: dict[str, str], chat_id: str = "") -> list[str]:
  """Run all checks. Returns list of error strings (empty = all good)."""
  errors: list[str] = []

  # Check 1: credentials exist
  app_id = credentials.get("app_id", "")
  app_secret = credentials.get("app_secret", "")
  if not app_id:
    errors.append("Missing app_id in credentials")
  if not app_secret:
    errors.append("Missing app_secret in credentials")
  if errors:
    return errors  # Can't continue without credentials

  # Check 2: can get token
  from .lark.auth import get_token
  try:
    token = get_token(app_id, app_secret)
  except Exception as e:
    errors.append(f"Token acquisition failed: {e}")
    return errors

  # Check 3: can get bot info
  from .lark import api as lark_api
  try:
    bot_info = lark_api.get_bot_info(token)
    if not bot_info.get("open_id"):
      errors.append("Bot info returned no open_id")
  except Exception as e:
    errors.append(f"Bot info check failed: {e}")

  # Check 4: if chat_id provided, can access chat
  if chat_id:
    try:
      lark_api.get_chat_info(token, chat_id)
    except Exception as e:
      errors.append(f"Chat access check failed for {chat_id}: {e}")

  return errors


# ---------------------------------------------------------------------------
# CardKit capability probe (CARDKIT_PLAN.md Phase 0, deliverable 3)
# ---------------------------------------------------------------------------

def cardkit_enabled(chat_id: str = "",
                    env: dict[str, str] | None = None) -> bool:
  """Whether this process may use the CardKit transport (CARDKIT_PLAN.md §5.1).

  ``NEMO_CARDKIT=0`` forces the full legacy path. ``NEMO_CARDKIT_CHATS`` is
  a comma-separated canary allowlist: when non-empty, only the listed chats
  may use CardKit; empty means all chats.
  """
  e = os.environ if env is None else env
  if e.get("NEMO_CARDKIT", "1").strip() == "0":
    return False
  canary = e.get("NEMO_CARDKIT_CHATS", "").strip()
  if canary:
    allowed = {c.strip() for c in canary.split(",") if c.strip()}
    return chat_id in allowed
  return True


def probe_cardkit(app_id: str, app_secret: str,
                  timeout: int = 15) -> tuple[CardKitCapability, str]:
  """Probe whether this app is authorized for CardKit. NEVER raises.

  Side-effect free by construction: it PATCHes the settings endpoint of a
  card_id that cannot exist. Lark's scope check runs before entity
  resolution, so the response tells us about ``cardkit:card:write`` without
  creating an entity (verified live 2026-12-11: scope missing → 99991672;
  with the scope the same call answers 200740).

  The detail string carries Lark's message (or the exception) so the
  startup warning is diagnosable without re-probing.
  """
  from .lark.api import BASE_URL
  from .lark.auth import get_token

  url = f"{BASE_URL}/cardkit/v1/cards/{_PROBE_CARD_ID}/settings"
  payload = json.dumps({
    # A valid settings body: with the scope, the entity check fails
    # (200740) before anything else can; without it, the scope check
    # fires first (99991672).
    "settings": json.dumps({"config": {"streaming_mode": False}}),
    "sequence": 1,
  }).encode()
  try:
    token = get_token(app_id, app_secret)
    req = urllib.request.Request(
      url, data=payload, method="PATCH",
      headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=utf-8",
      },
    )
    try:
      with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
      # Lark signals business errors — including scope denials — as HTTP
      # 4xx with a JSON body. Read it like a success. A non-JSON 4xx
      # (edge/WAF 403) fails the json.loads below and lands in "unknown".
      body = json.loads(e.read())
    code = body.get("code")
    msg = str(body.get("msg", ""))
  except Exception as e:
    return "unknown", f"{type(e).__name__}: {e}"

  if code == _SCOPE_MISSING_CODE:
    return "missing", msg
  if code == _ENTITY_ABSENT_CODE:
    return "ok", "scope authorized (200740 entity-absent as expected)"
  return "unknown", f"code={code} msg={msg}"


def announce_cardkit_capability(credentials: dict[str, str],
                                chat_id: str = "") -> str:
  """Probe CardKit once at startup, cache the outcome, and log it. Never raises.

  Returns ``"off"`` when CardKit is disabled by configuration, otherwise
  the probe's capability (``"ok"`` / ``"missing"`` / ``"unknown"``).
  A non-ok result means the process runs the legacy card transport —
  a degraded start by design (CARDKIT_PLAN.md §5.2), never a startup
  failure: ``run_preflight``'s error list stays reserved for checks
  whose failure makes the daemon unable to serve at all.
  """
  global _cached_capability, _cached_detail
  if not cardkit_enabled(chat_id):
    log.info("CardKit disabled by configuration — legacy card transport")
    _cached_capability = None
    _cached_detail = "disabled by configuration"
    return "off"
  capability, detail = probe_cardkit(
    credentials.get("app_id", ""), credentials.get("app_secret", ""))
  _cached_capability = capability
  _cached_detail = detail
  if capability == "ok":
    log.info("CardKit capability: ok")
  else:
    log.warning(
      "CardKit capability: %s (%s) — running legacy card transport",
      capability, detail)
  return capability


def cardkit_ready(chat_id: str = "") -> bool:
  """Whether this chat may use the CardKit entity transport right now.

  True only when BOTH hold: configuration enables CardKit for this chat
  (``cardkit_enabled``, incl. the ``NEMO_CARDKIT_CHATS`` canary) and the
  startup probe answered ``"ok"``. Not probed yet → False: the daemon
  runs the legacy transport rather than guessing (§5.2).
  """
  return cardkit_enabled(chat_id) and _cached_capability == "ok"


def cardkit_stream_enabled(chat_id: str = "") -> bool:
  """Whether Stage B's typewriter answer is enabled for this chat.

  Requires the entity transport (streaming_mode lives on the entity) and the
  independent ``NEMO_CARDKIT_STREAM=0`` kill switch (CARDKIT_PLAN.md §5.1).
  """
  if os.environ.get("NEMO_CARDKIT_STREAM", "1").strip() == "0":
    return False
  return cardkit_ready(chat_id)


def cardkit_capability() -> tuple[CardKitCapability | None, str]:
  """The cached startup-probe outcome (capability, detail) — for logs/tests.

  ``None`` capability means "not probed yet" (or disabled by config).
  """
  return _cached_capability, _cached_detail
