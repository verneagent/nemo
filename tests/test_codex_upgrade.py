import asyncio
from unittest.mock import AsyncMock, Mock

from nemo import codex_upgrade
from nemo.agent_factory import ModelCatalog
from nemo.codex_agent import CodexCodingAgent
from nemo.db import Database


def test_catalog_drift_requires_two_readable_catalogs(monkeypatch, tmp_path):
  cli = tmp_path / "node_modules" / ".bin" / "codex"
  cli.parent.mkdir(parents=True)
  cli.touch()
  monkeypatch.setattr(codex_upgrade, "_SIDECAR", tmp_path)
  monkeypatch.setattr(codex_upgrade.shutil, "which", lambda _: "/path/codex")
  monkeypatch.setattr(CodexCodingAgent, "_declared_sdk_version", lambda: "0.100")
  monkeypatch.setattr(CodexCodingAgent, "_installed_sdk_version", lambda: "0.100")
  catalogs = {str(cli): ("old",), "/path/codex": ("old", "new")}
  monkeypatch.setattr("nemo.agent_factory.query_codex_model_catalog",
                      lambda exe: ModelCatalog(visible=catalogs[exe]))
  monkeypatch.setattr("nemo.commands._cli_version",
                      lambda exe: "codex-cli 0.100" if exe == str(cli) else "codex-cli 0.101")
  assert codex_upgrade.probe() == codex_upgrade.CodexHealth(
    "drift", "0.100", "0.101", ("new",))
  catalogs[str(cli)] = ("old", "new")
  assert codex_upgrade.probe().state == "covered"
  catalogs[str(cli)] = ()
  assert codex_upgrade.probe().state == "unknown"
  monkeypatch.setattr(CodexCodingAgent, "_installed_sdk_version", lambda: "0.99")
  assert codex_upgrade.probe().badge == "↻"


def test_reminder_survives_restart_and_snoozes_per_version_pair(monkeypatch, tmp_path):
  monkeypatch.setattr("nemo.db.DB_BASE", str(tmp_path))
  monkeypatch.setattr(codex_upgrade.time, "time", Mock(return_value=1000.0))
  db = Database(str(tmp_path))
  channel = Mock(send_card=AsyncMock(side_effect=["om_first", "om_second"]),
                 update_card=AsyncMock())
  health = codex_upgrade.CodexHealth("drift", "0.100", "0.101", ("new",))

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
  health = codex_upgrade.CodexHealth("drift", "0.100", "0.101", ("new",))
  error = RuntimeError(codex_upgrade.failure_hint("Requires a newer version of Codex."))

  try:
    monitor.note_rendered_failure(error)
    asyncio.run(monitor._notify(health))
    assert db.codex_upgrade_notice("oc_chat", health.key) == ("", 0)
    channel.send_card.assert_not_awaited()
  finally:
    db.close()


def test_upgrade_confirmation_queues_the_existing_command_once(monkeypatch, tmp_path):
  monkeypatch.setattr("nemo.db.DB_BASE", str(tmp_path))
  monkeypatch.setattr(codex_upgrade, "source_checkout", lambda: False)
  db = Database(str(tmp_path))
  channel = Mock(send_card=AsyncMock(return_value="om_notice"),
                 update_card=AsyncMock(return_value="om_notice"))
  monitor = codex_upgrade.CodexUpgradeMonitor(channel, db, "oc_chat", lambda: True)
  monitor.health = codex_upgrade.CodexHealth("drift", "0.100", "0.101", ("new",))

  async def scenario():
    await monitor._notify(monitor.health)
    assert await monitor.action("review", "om_notice") == ""
    assert await monitor.action("confirm", "other_card") == ""
    assert await monitor.action("confirm", "om_notice") == "/upgrade"
    assert await monitor.action("confirm", "om_notice") == ""

  try:
    asyncio.run(scenario())
  finally:
    db.close()
