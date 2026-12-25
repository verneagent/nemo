"""Check the PATH Codex CLI for the App Server protocol Nemo uses."""

from __future__ import annotations

import asyncio
import logging
import json
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import cards
from .codex_app_server import (
  MIN_CODEX_VERSION, MIN_CODEX_VERSION_TEXT, codex_cli_executable, codex_version,
)

if TYPE_CHECKING:
  from .channel import Channel
  from .types import JsonObject
  from .db import Database

log = logging.getLogger(__name__)
INTERVAL = 24 * 60 * 60
SNOOZE = 7 * INTERVAL
ACTION_PREFIX = "codex_upgrade:"
_SCHEMA_METHODS = (
  "initialize", "account/login/start", "thread/start", "thread/resume", "thread/inject_items",
  "turn/start", "turn/steer", "turn/interrupt",
)


@dataclass(frozen=True)
class CodexHealth:
  state: str = "unknown"
  version: str = ""
  detail: str = ""

  @property
  def key(self) -> str:
    return f"app-server:{self.version}"

  @property
  def badge(self) -> str:
    return "⚠️" if self.state == "incompatible" else ""

  def report(self) -> str:
    if self.state == "compatible":
      return f"✅ PATH Codex `{self.version}` supports Nemo's App Server protocol."
    if self.state == "incompatible":
      return f"⚠️ PATH Codex `{self.version}` is missing App Server support for {self.detail}. {repair_guidance()}"
    return f"Codex App Server check unavailable. {self.detail}"


def probe() -> CodexHealth:
  from .commands import _cli_version

  executable = codex_cli_executable()
  version = _cli_version(executable)
  parsed = codex_version(version)
  if parsed is None:
    return CodexHealth(detail=f"CLI version check returned {version}.")
  if parsed < MIN_CODEX_VERSION:
    return CodexHealth("incompatible", version, f"Nemo's minimum CLI version ({MIN_CODEX_VERSION_TEXT})")
  try:
    with tempfile.TemporaryDirectory(prefix="nemo-codex-protocol-") as directory:
      result = subprocess.run(
        [executable, "app-server", "generate-json-schema", "--experimental", "--out", directory],
        capture_output=True, text=True, timeout=8,
      )
      if result.returncode:
        log.info("Codex schema generator failed: %s", result.stderr.strip())
        return CodexHealth("incompatible", version, "the protocol schema probe")
      root = Path(directory)
      requests = json.loads((root / "ClientRequest.json").read_text(encoding="utf-8"))
      methods = {
        name for variant in requests.get("oneOf", [])
        for name in variant.get("properties", {}).get("method", {}).get("enum", [])
      }
      missing = [method for method in _SCHEMA_METHODS if method not in methods]
      if missing:
        return CodexHealth("incompatible", version, ", ".join(missing))
      steer = json.loads((root / "v2" / "TurnSteerParams.json").read_text(encoding="utf-8"))
      if "clientUserMessageId" not in steer.get("properties", {}):
        return CodexHealth("incompatible", version, "Steer message receipts")
  except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
    log.warning("Codex App Server protocol check failed: %s", exc)
    return CodexHealth(version=version, detail="The local protocol schema could not be read.")
  return CodexHealth("compatible", version)


def repair_guidance() -> str:
  return (f"Update the Codex CLI on the daemon's PATH to {MIN_CODEX_VERSION_TEXT} or later "
          "with the package manager used to install it, then rerun `/upgrade check`.")


_FAILURE_HINT = ("<font color='grey'>Codex may need a newer CLI. "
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
          log.debug("Codex App Server check failed", exc_info=True)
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
      "Codex App Server needs an upgrade", body=body, color="yellow",
      buttons=[(label, ACTION_PREFIX + action, kind)
               for label, action, kind in buttons or []], chat_id=self.chat_id,
    )

  async def _notify(self, health: CodexHealth) -> float:
    if health.state != "incompatible":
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
      if health.state != "incompatible" or not self.is_active():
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
        updated = await self.channel.update_card(message_id, self._card(
          body, [("Remind me in 7 days", "snooze", "default")]))
        if updated and updated != message_id:
          self.db.save_codex_upgrade_notice(self.chat_id, health.key, updated)
    return ""
