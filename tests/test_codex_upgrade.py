import asyncio
import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import AsyncMock, Mock

from nemo import codex_upgrade
from nemo.db import Database


def test_local_protocol_probe_uses_path_cli_and_checks_receipts(monkeypatch):
  missing_receipt = False

  def generate(args, **kwargs):
    assert args[:4] == ["/path/codex", "app-server", "generate-json-schema", "--experimental"]
    root = Path(args[-1])
    (root / "v2").mkdir()
    (root / "ClientRequest.json").write_text(json.dumps({"oneOf": [
      {"properties": {"method": {"enum": [method]}}}
      for method in codex_upgrade._SCHEMA_METHODS
    ]}))
    (root / "v2" / "TurnSteerParams.json").write_text(json.dumps({
      "properties": {} if missing_receipt else {"clientUserMessageId": {}},
    }))
    return CompletedProcess(args, 0)

  monkeypatch.setattr(codex_upgrade, "codex_cli_executable", lambda: "/path/codex")
  monkeypatch.setattr("nemo.commands._cli_version", lambda exe: "codex-cli 0.180.0")
  monkeypatch.setattr(codex_upgrade.subprocess, "run", generate)
  assert codex_upgrade.probe().state == "compatible"
  missing_receipt = True
  assert codex_upgrade.probe() == codex_upgrade.CodexHealth(
    "incompatible", "codex-cli 0.180.0", "Steer message receipts")


def test_upgrade_check_and_runtime_use_the_same_minimum_codex_version(monkeypatch):
  monkeypatch.setattr("nemo.commands._cli_version", lambda _: "codex-cli 0.179.0")
  generate = Mock()
  monkeypatch.setattr(codex_upgrade.subprocess, "run", generate)
  result = codex_upgrade.probe()
  assert result.state == "incompatible"
  assert "0.180.0" in result.detail
  generate.assert_not_called()


def test_reminder_survives_restart_and_snoozes_per_path_version(monkeypatch, tmp_path):
  monkeypatch.setattr("nemo.db.DB_BASE", str(tmp_path))
  monkeypatch.setattr(codex_upgrade.time, "time", Mock(return_value=1000.0))
  db = Database(str(tmp_path))
  channel = Mock(send_card=AsyncMock(side_effect=["om_first", "om_second"]),
                 update_card=AsyncMock())
  health = codex_upgrade.CodexHealth("incompatible", "codex-cli 0.179.0", "turn/steer")

  async def scenario():
    reminder = codex_upgrade.CodexUpgradeMonitor(channel, db, "oc_chat", lambda: True)
    await reminder._notify(health)
    restarted = codex_upgrade.CodexUpgradeMonitor(channel, db, "oc_chat", lambda: True)
    restarted.health = health
    await restarted._notify(health)
    assert channel.send_card.await_count == 1
    await restarted.action("snooze", "om_first")
    codex_upgrade.time.time.return_value += codex_upgrade.SNOOZE - 1
    await restarted._notify(health)
    assert channel.send_card.await_count == 1
    codex_upgrade.time.time.return_value += 1
    await restarted._notify(health)
    assert channel.send_card.await_count == 2
    assert db.codex_upgrade_notice("oc_chat", health.key) == ("om_second", 0)

  try:
    asyncio.run(scenario())
  finally:
    db.close()


def test_failed_turn_can_pick_up_version_hint_from_stderr():
  assert "/upgrade check" in codex_upgrade.failure_hint(
    "request failed", "Model metadata for 'new-model' not found.")
  assert "/upgrade check" in codex_upgrade.failure_hint("Requires a newer version of Codex.")
  assert codex_upgrade.failure_hint("request failed", "file not found") == "request failed"


def test_rendered_failure_and_proactive_card_share_deduplication(monkeypatch, tmp_path):
  monkeypatch.setattr("nemo.db.DB_BASE", str(tmp_path))
  db = Database(str(tmp_path))
  channel = Mock(send_card=AsyncMock())
  monitor = codex_upgrade.CodexUpgradeMonitor(channel, db, "oc_chat", lambda: True)
  health = codex_upgrade.CodexHealth("incompatible", "codex-cli 0.179.0", "turn/steer")
  error = RuntimeError(codex_upgrade.failure_hint("Requires a newer version of Codex."))

  try:
    monitor.note_rendered_failure(error)
    asyncio.run(monitor._notify(health))
    assert db.codex_upgrade_notice("oc_chat", health.key) == ("", 0)
    channel.send_card.assert_not_awaited()
  finally:
    db.close()


def test_cli_upgrade_card_only_displays_local_cli_guidance(monkeypatch, tmp_path):
  monkeypatch.setattr("nemo.db.DB_BASE", str(tmp_path))
  db = Database(str(tmp_path))
  channel = Mock(send_card=AsyncMock(return_value="om_notice"),
                 update_card=AsyncMock(return_value="om_notice"))
  monitor = codex_upgrade.CodexUpgradeMonitor(channel, db, "oc_chat", lambda: True)
  monitor.health = codex_upgrade.CodexHealth("incompatible", "codex-cli 0.179.0", "turn/steer")

  async def scenario():
    await monitor._notify(monitor.health)
    assert await monitor.action("review", "om_notice") == ""
    assert await monitor.action("confirm", "other_card") == ""
    assert await monitor.action("confirm", "om_notice") == ""
    assert await monitor.action("confirm", "om_notice") == ""

  try:
    asyncio.run(scenario())
  finally:
    db.close()
