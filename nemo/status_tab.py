"""Show model, agent status, and reasoning effort as Lark chat tabs."""

from __future__ import annotations

import logging

from .types import JsonObject

log = logging.getLogger(__name__)

_BASE_URL = "https://github.com/verneagent/nemo"
_STATUS_MARKER = "type=nemo-status"
_MODEL_MARKER = "type=nemo-model"
_EFFORT_MARKER = "type=nemo-effort"
TAB_URL = f"{_BASE_URL}?{_STATUS_MARKER}"
MODEL_TAB_URL = f"{_BASE_URL}?{_MODEL_MARKER}"
EFFORT_TAB_URL = f"{_BASE_URL}?{_EFFORT_MARKER}"

_STATUS_EMOJI = {
  "idle": "🟢",
  "working": "🟡",
  "stopped": "🔴",
}


def _find_tab_by_marker(tabs: list[JsonObject], marker: str) -> JsonObject | None:
  """Find a tab by URL marker."""
  for tab in tabs:
    url = (tab.get("tab_content") or {}).get("url", "")
    if marker in url:
      return tab
  return None


def update_status(token: str, chat_id: str, model: str,
                  status: str = "idle", agent: str = "", badge: str = "",
                  *, effort: str | None = None) -> None:
  """Create or update the chat tabs. An empty effort follows the backend.

  ``agent`` is rendered next to the status emoji so the user can see
  at a glance which coding agent the daemon is running. Empty string
  keeps the legacy emoji-only tab for callers that haven't been migrated.
  """
  from .lark import api as lark_api

  emoji = _STATUS_EMOJI.get(status, "🟢")
  status_label = f"{emoji} {agent}" if agent else emoji
  if badge:
    status_label += f" {badge}"
  try:
    tabs = lark_api.list_chat_tabs(token, chat_id)

    desired = [(status_label, TAB_URL, _STATUS_MARKER), (model, MODEL_TAB_URL, _MODEL_MARKER)]
    if effort is not None:
      level = effort.removeprefix("Default ")
      if level.startswith("Catalog "):
        level = "~" + level.removeprefix("Catalog ")
      desired.append((f"⚡ {level or 'auto'}", EFFORT_TAB_URL, _EFFORT_MARKER))
    for label, url, marker in desired:
      tab = _find_tab_by_marker(tabs, marker)
      if tab is None:
        lark_api.create_chat_tab(token, chat_id, label, url)
      elif tab.get("tab_name") != label and (tab_id := tab.get("tab_id")):
        lark_api.update_chat_tab(token, chat_id, tab_id, label, url)

    # Move pin tab to the end
    _sort_pin_last(token, chat_id)

  except Exception as e:
    log.warning("Status tab update failed: %s", e)


def _sort_pin_last(token: str, chat_id: str) -> None:
  """Re-order tabs so pin is last."""
  from .lark import api as lark_api

  tabs = lark_api.list_chat_tabs(token, chat_id)
  non_pin = [t["tab_id"] for t in tabs if t.get("tab_type") != "pin"]
  pin = [t["tab_id"] for t in tabs if t.get("tab_type") == "pin"]
  if pin and tabs[-1].get("tab_type") != "pin":
    lark_api.sort_chat_tabs(token, chat_id, non_pin + pin)


def remove_tab(token: str, chat_id: str) -> None:
  """Remove the Nemo tabs."""
  from .lark import api as lark_api

  try:
    tabs = lark_api.list_chat_tabs(token, chat_id)
    tab_ids = []
    for marker in (_STATUS_MARKER, _MODEL_MARKER, _EFFORT_MARKER):
      tab = _find_tab_by_marker(tabs, marker)
      if tab and tab.get("tab_id"):
        tab_ids.append(tab["tab_id"])
    if tab_ids:
      lark_api.delete_chat_tab(token, chat_id, tab_ids)
  except Exception as e:
    log.warning("Status tab removal failed: %s", e)
