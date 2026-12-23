"""Compare Nemo's bundled Codex runtime with the model picker source."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import cards

if TYPE_CHECKING:
  from .channel import Channel
  from .types import JsonObject
  from .db import Database

log = logging.getLogger(__name__)
INTERVAL = 24 * 60 * 60
SNOOZE = 7 * INTERVAL
ACTION_PREFIX = "codex_upgrade:"
_SIDECAR = Path(__file__).resolve().parent / "codex_sidecar"


@dataclass(frozen=True)
class CodexHealth:
  state: str = "unknown"
  bundled_version: str = ""
  path_version: str = ""
  missing: tuple[str, ...] = ()

  @property
  def key(self) -> str:
    return f"{self.bundled_version}|{self.path_version}"

  @property
  def badge(self) -> str:
    return {"drift": "⚠️", "stale": "↻"}.get(self.state, "")

  def report(self) -> str:
    if self.state == "drift":
      sample = ", ".join(f"`{slug}`" for slug in self.missing[:5])
      if len(self.missing) > 5:
        sample += ", …"
      return (
        f"⚠️ Codex sidecar `{self.bundled_version}` is missing "
        f"{len(self.missing)} models listed by PATH Codex `{self.path_version}`: "
        f"{sample}. Run `/upgrade check` for repair guidance."
      )
    if self.state == "stale":
      return (
        f"↻ Codex sidecar SDK pin is `{self.path_version}`, installed SDK is "
        f"`{self.bundled_version}`. Run `/restart` to reload the sidecar dependencies."
      )
    if self.state == "covered":
      return "✅ Codex sidecar covers the PATH Codex model catalog."
    return "Codex sidecar catalog comparison unavailable."


def probe() -> CodexHealth:
  from .agent_factory import query_codex_model_catalog
  from .codex_agent import CodexCodingAgent
  from .commands import _cli_version

  # Use the same version readers as the install/restart path.
  expected = CodexCodingAgent._declared_sdk_version()
  installed = CodexCodingAgent._installed_sdk_version()
  if expected and installed and expected != installed:
    return CodexHealth("stale", installed, expected)
  path_cli = shutil.which("codex")
  bundled_cli = _SIDECAR / "node_modules" / ".bin" / "codex"
  if not path_cli or not bundled_cli.is_file():
    log.debug("Codex catalog comparison requires both PATH and bundled Codex")
    return CodexHealth()
  path_models = query_codex_model_catalog(path_cli).visible
  bundled_models = query_codex_model_catalog(str(bundled_cli)).visible
  if not path_models or not bundled_models:
    log.debug("Codex catalog comparison could not read both catalogs")
    return CodexHealth()
  bundled_slugs = set(bundled_models)
  missing = tuple(slug for slug in path_models if slug not in bundled_slugs)
  if not missing:
    return CodexHealth("covered")
  versions = [_cli_version(str(bundled_cli)), _cli_version(path_cli)]
  if any(not re.fullmatch(r"codex-cli [0-9][0-9A-Za-z.+-]*", v) for v in versions):
    log.debug("Codex catalog comparison could not read both versions")
    return CodexHealth()
  return CodexHealth("drift", versions[0].removeprefix("codex-cli "),
                     versions[1].removeprefix("codex-cli "), missing)


def source_checkout() -> bool:
  from .lifecycle import is_editable_install
  from .version import get_version_info

  return is_editable_install() or get_version_info().source == "source checkout"


def repair_guidance() -> str:
  if source_checkout():
    return ("Update both Codex pins in `nemo/codex_sidecar/package.json`, "
            "run `npm install` in that directory to update the lockfile, "
            "run Codex tests, then use `/restart`.")
  return ("If the latest Nemo release contains the newer sidecar, run "
          "`/upgrade` to install it and restart.")


_FAILURE_HINT = ("<font color='grey'>Codex may need a newer sidecar. "
                 "Run /upgrade check for details.</font>")


def failure_hint(message: str, stderr: str = "") -> str:
  evidence = f"{message}\n{stderr}".lower()
  if ("requires a newer version of codex" in evidence
      or re.search(r"model metadata for [^\n]+ not found", evidence)):
    return f"{message}\n\n{_FAILURE_HINT}"
  return message


class CodexUpgradeMonitor:
  """Own the per-chat reminder and serialize checks with card actions."""

  def __init__(self, channel: Channel, db: Database, chat_id: str,
               is_active: Callable[[], bool]):
    self.channel = channel
    self.db = db
    self.chat_id = chat_id
    self.is_active = is_active
    self.health = CodexHealth()
    self.checked_at = float("-inf")
    self._lock = asyncio.Lock()
    self._wake = asyncio.Event()
    self._failure_hint_shown = False

  def wake(self) -> None:
    self._wake.set()

  def note_rendered_failure(self, error: Exception) -> None:
    if self.is_active() and str(error).endswith(_FAILURE_HINT):
      self._failure_hint_shown = True
      self.wake()

  async def check(self, *, force: bool = False) -> CodexHealth:
    async with self._lock:
      if force or time.monotonic() - self.checked_at >= INTERVAL:
        try:
          self.health = await asyncio.to_thread(probe)
        except Exception:
          log.debug("Codex catalog comparison failed", exc_info=True)
          self.health = CodexHealth()
        self.checked_at = time.monotonic()
        if force:
          self.wake()
      return self.health

  async def run(self) -> None:
    while True:
      self._wake.clear()
      delay = INTERVAL
      try:
        if self.is_active():
          health = await self.check()
          if self.is_active():
            await self.channel.set_codex_upgrade_badge(health.badge)
            delay = await self._notify(health)
      except Exception:
        log.debug("Codex upgrade reminder check failed", exc_info=True)
      try:
        await asyncio.wait_for(self._wake.wait(), timeout=delay)
      except TimeoutError:
        pass

  def _card(
    self, body: str, buttons: list[tuple[str, str, str]] | None = None,
  ) -> JsonObject:
    return cards.build_card(
      "Codex sidecar needs an upgrade", body=body, color="yellow",
      buttons=[(label, ACTION_PREFIX + action, kind)
               for label, action, kind in buttons or []], chat_id=self.chat_id,
    )

  async def _notify(self, health: CodexHealth) -> float:
    if health.state != "drift":
      self._failure_hint_shown = False
      return INTERVAL
    async with self._lock:
      saved = self.db.codex_upgrade_notice(self.chat_id, health.key)
      if self._failure_hint_shown:
        self._failure_hint_shown = False
        if saved is None:
          self.db.save_codex_upgrade_notice(self.chat_id, health.key, "")
          return INTERVAL
      if saved:
        if not saved[1]:
          return INTERVAL
        remaining = saved[1] - time.time()
        if remaining > 0:
          return min(INTERVAL, remaining)
      message_id = await self.channel.send_card(
        self.chat_id, self._card(health.report(), [
          ("View repair options", "details", "primary"),
          ("Remind me in 7 days", "snooze", "default"),
        ]))
      self.db.save_codex_upgrade_notice(self.chat_id, health.key, message_id)
      return INTERVAL

  async def action(self, action: str, message_id: str) -> str:
    """Handle an authorized card action and return any command to queue."""
    async with self._lock:
      health = self.health
      if health.state != "drift" or not self.is_active():
        return ""
      saved = self.db.codex_upgrade_notice(self.chat_id, health.key)
      if not saved or not message_id or saved[0] != message_id or saved[1]:
        return ""
      body = health.report()
      if action == "snooze":
        self.db.save_codex_upgrade_notice(
          self.chat_id, health.key, message_id, time.time() + SNOOZE)
        self.wake()
        await self.channel.update_card(message_id, self._card(
          body + "\n\nReminder snoozed for 7 days."))
      elif action in ("details", "review"):
        is_source = source_checkout()
        if action == "review" and not is_source:
          body += ("\n\nUpgrade Nemo and restart? The upgrade will wait for "
                   "the current turn and requires closing any active forks.")
          button = ("Confirm upgrade", "confirm", "danger")
        else:
          body += "\n\n" + repair_guidance()
          button = ("Ask coding agent to prepare upgrade", "prepare", "primary") if is_source else (
            "Review upgrade", "review", "primary")
        updated = await self.channel.update_card(message_id, self._card(
          body, [button, ("Remind me in 7 days", "snooze", "default")]))
        if updated and updated != message_id:
          self.db.save_codex_upgrade_notice(self.chat_id, health.key, updated)
      elif action in ("confirm", "prepare") and (action == "prepare") == source_checkout():
        if action == "confirm":
          command = "/upgrade"
        else:
          repo = _SIDECAR.parent.parent
          command = (
            f"In the Nemo source checkout at {repo}, update the Codex sidecar "
            f"from {health.bundled_version} to {health.path_version}. "
            "Update both dependency pins and the lockfile, run the Codex tests, "
            "and commit the upgrade."
          )
        await self.channel.update_card(message_id, self._card(
          body + "\n\nUpgrade request queued."))
        self.db.save_codex_upgrade_notice(self.chat_id, health.key, "")
        return command
    return ""
