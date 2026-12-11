"""Hermetic test env: strip host-shell vars that nemo reads at runtime.

Dev shells (especially inside Claude Code) export ANTHROPIC_*/CLAUDE_CODE_*
and provider keys; nemo's _build_options passes them through to the SDK
subprocess, so any test that builds options without an explicit patch.dict
silently inherits the host shell (e.g. ANTHROPIC_DEFAULT_OPUS_MODEL=k3
broke test_claude_shell_env_passthrough_overlay). Tests that need a var
set it via mock.patch.dict, which overlays on top of this sanitized env.
"""

import os
import urllib.parse
import urllib.request

import pytest

from nemo import fork_workspace

_STRIP_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_", "NEMO_")
_STRIP_EXACT = {
  "CLAUDECODE",
  "CLAUDE_AGENT_SDK_VERSION",
  "DEEPSEEK_API_KEY",
  "KIMI_API_KEY",
  "BAILIAN_API_KEY",
}


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
  for key in list(os.environ):
    if key.startswith(_STRIP_PREFIXES) or key in _STRIP_EXACT:
      monkeypatch.delenv(key, raising=False)
  # A `git commit` hook running in a WORKTREE additionally exports GIT_DIR
  # (plus an absolute GIT_INDEX_FILE) pointing at the OUTER repo, so a
  # nested `git -C <tmp>` in any test would operate on the outer repo —
  # that truncated the cardkit worktree's index and set core.bare=true in
  # the main checkout (2026-12-11). Strip the leaks for EVERY test so no
  # subprocess can inherit them; fork_workspace._GIT_ENV_LEAKS is the
  # single source of truth for the variable names.
  for key in fork_workspace._GIT_ENV_LEAKS:
    monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _hermetic_network(monkeypatch):
  """Fail a UNIT test that reaches the real network instead of patching it.

  A LarkChannel test that exercises the token-retry path and forgets to patch
  ``lark_auth.get_token`` used to escape the suite and POST to Lark's real
  token endpoint; the only symptom was a confusing
  ``RuntimeError: Token error: {'code': 10003 ...}`` (2026-12-11, Stage A2b1).
  Silent real traffic makes tests slow, flaky and dependent on credentials.

  The guard sits on the single network boundary (``urllib.request.urlopen``)
  and passes loopback through (tests spawn local HTTP servers). A test that
  needs a canned response patches ``urllib.request.urlopen`` or the caller
  itself, which overrides this fixture for the duration of that patch.
  """
  real_urlopen = urllib.request.urlopen

  def guarded(url, *args, **kwargs):
    full = url.full_url if isinstance(url, urllib.request.Request) else str(url)
    parsed = urllib.parse.urlsplit(full)
    loopback = ("127.0.0.1", "localhost", "::1")
    if parsed.scheme not in ("http", "https") or parsed.hostname in loopback:
      return real_urlopen(url, *args, **kwargs)
    raise AssertionError(
      f"unit test attempted a real network call to {full!r}; patch the "
      "caller (e.g. nemo.lark.auth.get_token) or urllib.request.urlopen")

  monkeypatch.setattr(urllib.request, "urlopen", guarded)
