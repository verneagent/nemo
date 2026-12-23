"""Tests for nemo.__main__ — CLI entry point."""

from unittest import mock

import pytest

from nemo.__main__ import main


@pytest.fixture(autouse=True)
def _stub_cardkit_probe():
  """The CardKit capability probe (CARDKIT_PLAN.md Phase 0) does real HTTP
  at startup; unit tests driving main() must stay hermetic. The probe's own
  behavior is covered in tests/test_preflight.py."""
  with mock.patch("nemo.preflight.announce_cardkit_capability",
                  return_value="ok"):
    yield


def _fake_asyncio_run(coro):
  coro.close()
  return 0


def test_no_chat_id_no_credentials():
  """Without --chat-id and no credentials, should return 1."""
  with mock.patch("sys.argv", ["nemo", "--project-dir", "/tmp"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials", return_value=None):
        result = main()
        assert result == 1


def test_no_chat_id_no_matching_group(tmp_path):
  """Without --chat-id and no matching group, should return 1."""
  with mock.patch("sys.argv", ["nemo", "--project-dir", str(tmp_path)]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.lark.auth.get_token", return_value="tok"):
          with mock.patch("nemo.workspace.discover_chat_id", return_value=None):
            result = main()
          assert result == 1


def test_invalid_project_dir():
  """Should return 1 for non-existent directory."""
  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", "/nonexistent/path"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      result = main()
      assert result == 1


def test_invalid_chat_id_rejected_at_argparse():
  """A chat_id that doesn't start with 'oc_' must fail argparse early
  rather than spawn a daemon that mis-evicts every other nemo on the
  host (see _cmdline_targets_chat regression history)."""
  with mock.patch("sys.argv", ["nemo", "--chat-id", "0",
                                "--project-dir", "/tmp"]):
    with pytest.raises(SystemExit) as exc:
      main()
    assert exc.value.code == 2  # argparse error exit code


def test_top_level_help_mentions_gc_commands(capsys):
  with mock.patch("sys.argv", ["nemo", "--help"]):
    with pytest.raises(SystemExit) as exc:
      main()
    assert exc.value.code == 0

  out = capsys.readouterr().out
  assert "Maintenance commands:" in out
  assert "nemo gc list" in out
  assert "nemo gc clean" in out


def test_empty_chat_id_still_allowed():
  """Empty --chat-id means auto-discover; must not be rejected."""
  with mock.patch("sys.argv", ["nemo", "--chat-id", "", "--project-dir", "/tmp"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials", return_value=None):
        result = main()
        assert result == 1  # fails later for missing creds, NOT at argparse


def test_valid_args_calls_main_loop(tmp_path):
  """Should call main_loop with parsed args."""
  project = str(tmp_path)
  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_test",
                                "--project-dir", project,
                                "--model", "claude-sonnet-4-6"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            mock_asyncio.run.side_effect = _fake_asyncio_run
            result = main()
            assert result == 0
            mock_asyncio.run.assert_called_once()


def test_default_model(tmp_path):
  """The default agent uses its configured model."""
  project = str(tmp_path)
  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            mock_asyncio.run.side_effect = _fake_asyncio_run
            main()
            mock_asyncio.run.assert_called_once()


def test_verbose_flag(tmp_path):
  """--verbose should set debug logging."""
  project = str(tmp_path)
  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project, "-v"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            with mock.patch("logging.basicConfig") as mock_logging:
              mock_asyncio.run.side_effect = _fake_asyncio_run
              main()
              mock_logging.assert_called_once()
              assert mock_logging.call_args[1]["level"] == 10  # DEBUG


def test_system_prompt_file_is_read_and_passed(tmp_path):
  project = str(tmp_path)
  sp_file = tmp_path / "sp.txt"
  sp_file.write_text("Respect the code style.\n")
  captured = {}

  def _capture_asyncio_run(coro):
    captured["frame"] = coro.cr_frame
    coro.close()
    return 0

  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project,
                                "--system-prompt-file", str(sp_file)]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            mock_asyncio.run.side_effect = _capture_asyncio_run
            result = main()
            assert result == 0
            frame = captured["frame"]
            assert frame is not None
            assert frame.f_locals["system_prompt"] == "Respect the code style."


def test_system_prompt_file_missing_returns_error(tmp_path):
  project = str(tmp_path)
  missing = str(tmp_path / "nope.txt")
  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project,
                                "--system-prompt-file", missing]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        result = main()
        assert result == 1


def test_codex_agent_uses_agent_default_model(tmp_path):
  from nemo.agent_factory import ModelCatalog

  project = str(tmp_path)
  captured = {}

  def _capture_asyncio_run(coro):
    captured["frame"] = coro.cr_frame
    coro.close()
    return 0

  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project,
                                "--agent", "codex"]), mock.patch(
      "nemo.agent_factory.query_codex_model_catalog",
      return_value=ModelCatalog(visible=("gpt-6.3-astra",)),
    ):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            mock_asyncio.run.side_effect = _capture_asyncio_run
            result = main()
            assert result == 0
            frame = captured["frame"]
            assert frame is not None
            assert frame.f_locals["model"] == "default"
            assert frame.f_locals["agent"] == "codex"


def test_opencode_agent_uses_agent_default_model(tmp_path):
  project = str(tmp_path)
  captured = {}

  def _capture_asyncio_run(coro):
    captured["frame"] = coro.cr_frame
    coro.close()
    return 0

  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project,
                                "--agent", "opencode"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            mock_asyncio.run.side_effect = _capture_asyncio_run
            result = main()
            assert result == 0
            frame = captured["frame"]
            assert frame is not None
            assert frame.f_locals["model"] == "default"
            assert frame.f_locals["agent"] == "opencode"


def test_antigravity_agent_uses_agent_default_model(tmp_path):
  project = str(tmp_path)
  captured = {}

  def _capture_asyncio_run(coro):
    captured["frame"] = coro.cr_frame
    coro.close()
    return 0

  with mock.patch("sys.argv", ["nemo", "--chat-id", "oc_1",
                                "--project-dir", project,
                                "--agent", "antigravity"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
            mock_asyncio.run.side_effect = _capture_asyncio_run
            result = main()
            assert result == 0
            frame = captured["frame"]
            assert frame is not None
            # `default` is always compatible, so resolve_boot_model must not
            # reach for `agy models` (which needs a signed-in CLI).
            assert frame.f_locals["model"] == "default"
            assert frame.f_locals["agent"] == "antigravity"


def test_init_exception_logged_and_returns_1(tmp_path, caplog):
  """Regression: an uncaught exception during early init (e.g. get_token
  raising on a network glitch) must reach the per-PID log file via the
  logging system, not just stderr — `nemobg` redirects stderr to
  /dev/null, so an unlogged init failure leaves a 0-byte log file and no
  trace of why the daemon "didn't start".
  """
  import logging

  project = str(tmp_path)
  with mock.patch("sys.argv", ["nemo", "--project-dir", project]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        # Simulate the production failure: get_token raises during workspace
        # discovery (the same RuntimeError as a Lark API hiccup).
        with mock.patch("nemo.lark.auth.get_token",
                        side_effect=RuntimeError("Token error: HTTP 502")):
          with caplog.at_level(logging.ERROR, logger="nemo"):
            result = main()

  assert result == 1
  startup_errors = [
    r for r in caplog.records
    if r.levelno >= logging.ERROR and "Startup failed" in r.getMessage()
  ]
  assert startup_errors, (
    f"expected a 'Startup failed' ERROR record, got: "
    f"{[(r.levelname, r.getMessage()) for r in caplog.records]}"
  )
  rec = startup_errors[0]
  msg = rec.getMessage()
  assert "RuntimeError" in msg
  assert "Token error" in msg
  # Traceback must be attached so the log file gets the full diagnostic
  assert rec.exc_info is not None and rec.exc_info[0] is RuntimeError


def test_preflight_failure_logged_and_returns_1(tmp_path, caplog):
  """Regression: 'clean return 1' paths (preflight errors, missing
  credentials, etc.) print to stderr and return — they don't raise. With
  nemobg redirecting stderr to /dev/null, those failures left a 0-byte
  per-PID log too. _startup_fail must dual-write to log + stderr.
  """
  import logging

  project = str(tmp_path)
  with mock.patch("sys.argv",
                  ["nemo", "--chat-id", "oc_x", "--project-dir", project]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        # Preflight returns errors (Lark API hiccup) — main should log
        # each one to per-PID file before returning 1.
        with mock.patch("nemo.preflight.run_preflight",
                        return_value=[
                          "Bot info check failed: Remote end closed connection",
                          "Chat access check failed for oc_x: timeout",
                        ]):
          with caplog.at_level(logging.ERROR, logger="nemo"):
            result = main()

  assert result == 1
  preflight_errors = [
    r for r in caplog.records
    if r.levelno >= logging.ERROR and "Preflight error" in r.getMessage()
  ]
  assert len(preflight_errors) == 2, (
    f"expected both preflight errors logged, got: "
    f"{[r.getMessage() for r in preflight_errors]}"
  )
  assert any("Bot info check failed" in r.getMessage() for r in preflight_errors)
  assert any("Chat access check failed" in r.getMessage() for r in preflight_errors)


def test_missing_cardkit_scope_refuses_startup(tmp_path, caplog):
  """There is ONE card transport, so a daemon without CardKit must NOT run.

  ``announce_cardkit_capability`` raises when the app lacks
  ``cardkit:card:write`` (or the probe stays inconclusive after its
  retries). Startup must turn that into a clean exit-1 — before the event
  loop starts — instead of silently running a second, legacy card kind.
  The permanent control is the user's decision recorded here: an operational
  gate, not a degradation.
  """
  import logging

  from nemo.preflight import CardKitUnavailableError

  project = str(tmp_path)
  with mock.patch("sys.argv",
                  ["nemo", "--chat-id", "oc_x", "--project-dir", project]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with mock.patch("nemo.config.load_credentials",
                      return_value={"app_id": "a", "app_secret": "s", "email": ""}):
        with mock.patch("nemo.preflight.run_preflight", return_value=[]):
          with mock.patch(
              "nemo.preflight.announce_cardkit_capability",
              side_effect=CardKitUnavailableError("missing cardkit:card:write")):
            with mock.patch("nemo.__main__.asyncio") as mock_asyncio:
              with caplog.at_level(logging.ERROR, logger="nemo"):
                result = main()

  assert result == 1
  assert not mock_asyncio.run.called, (
    "startup must refuse before entering the event loop")
  assert any("CardKit" in r.getMessage() or "cardkit" in r.getMessage()
             for r in caplog.records), caplog.text


def test_invalid_project_dir_logged(tmp_path, caplog):
  """Same dual-write requirement for the project-dir-not-a-directory path."""
  import logging
  with mock.patch("sys.argv",
                  ["nemo", "--chat-id", "oc_x",
                   "--project-dir", "/definitely/does/not/exist/anywhere"]):
    with mock.patch("nemo.__main__._ensure_agent_runtime"):
      with caplog.at_level(logging.ERROR, logger="nemo"):
        result = main()
  assert result == 1
  assert any("is not a directory" in r.getMessage()
             for r in caplog.records if r.levelno >= logging.ERROR), (
    "project-dir failure must be logged via logger so per-PID file captures it"
  )
