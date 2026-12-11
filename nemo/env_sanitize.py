"""Drop model-routing environment inherited from a parent Claude session.

A Nemo daemon is sometimes started from inside another Claude Code process —
a model in a different Nemo chat runs ``nemo --chat-id ... --model <m>`` from
its Bash tool. The child daemon inherits that session's whole environment,
including the ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_*_MODEL`` /
``CLAUDE_CODE_*`` values that were chosen for the PARENT's model.

Those values describe the parent session, not the user's shell. Keeping them
broke WebFetch on a local-model chat (2026-12-11,
oc_623b670aac618d155b0c76a1da8f74d7): the daemon correctly resolved the
``Qwen4-35B-A3B-oQ8e-mtp`` preset on ``http://127.0.0.1:8000`` and answered
main turns with it, but the leaked ``ANTHROPIC_DEFAULT_HAIKU_MODEL=
deepseek-v4.1-flash`` survived ``ClaudeCodingAgent._build_env``'s
``setdefault`` fan-out. WebFetch and session-title generation run on the
small/haiku tier, so they asked the omlx endpoint for a model it does not
serve — ``Model 'deepseek-v4.1-flash' not found`` surfaced to the user as
"There's an issue with the selected model (deepseek-v4.1-flash)".

Genuine shell exports must keep working (see
``test_claude_shell_env_passthrough_overlay``), so scrubbing is conditional:
``CLAUDE_CODE_ENTRYPOINT`` is set by the Claude CLI and inherited by every
grandchild, which is exactly the "we are inside a Claude session" signal.
A daemon launched from an ordinary shell has no marker and is untouched.
"""

from __future__ import annotations

from collections.abc import MutableMapping
import logging

log = logging.getLogger(__name__)

SESSION_MARKER = "CLAUDE_CODE_ENTRYPOINT"
_SESSION_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_")


def scrub_inherited_session_env(environ: MutableMapping[str, str]) -> list[str]:
  """Remove ``ANTHROPIC_*`` / ``CLAUDE_CODE_*`` inherited from a parent
  Claude session.

  Returns the removed key names (empty when the process was not started
  from inside a Claude session), so callers and tests can see what
  happened. The daemon's own provider/model configuration is resolved
  from presets or flags afterwards, so it does not need any of these.
  """
  if not environ.get(SESSION_MARKER):
    return []
  removed = sorted(
    key for key in list(environ) if key.startswith(_SESSION_ENV_PREFIXES))
  for key in removed:
    del environ[key]
  if removed:
    log.warning(
      "Dropped %d inherited Claude-session env var(s) (%s was set; this "
      "process was started from inside a Claude session): %s — the daemon's "
      "own provider/model configuration must win",
      len(removed), SESSION_MARKER, ", ".join(removed))
  return removed
