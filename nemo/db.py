"""SQLite database for sessions, messages, and working state."""

from __future__ import annotations

import os
import sqlite3
import time

from .config import DB_BASE

#: How much of a sent message's text is persisted. Enough to quote in a
#: follow-up; the full text always lives in Lark (and in a card artifact).
RECORDED_TEXT_LIMIT = 500
#: Appended when a longer text is stored, so a quote is visibly cut rather
#: than silently 500 chars short.
TRUNCATION_MARKER = "\n…[truncated — re-quote the card to read the full text]"


def truncate_recorded_text(text: str) -> str:
  if len(text) <= RECORDED_TEXT_LIMIT:
    return text
  return text[:RECORDED_TEXT_LIMIT] + TRUNCATION_MARKER


def is_truncated_text(text: str) -> bool:
  return text.endswith(TRUNCATION_MARKER)


def _db_path(project_dir: str) -> str:
  """Compute the DB path for a project directory."""
  import hashlib
  import platform
  machine = platform.node().split(".")[0]
  folder = project_dir.replace("/", "-").strip("-")
  workspace = f"{machine}-{folder}"
  project_hash = hashlib.md5(workspace.encode()).hexdigest()[:12]
  db_dir = os.path.join(DB_BASE, project_hash)
  os.makedirs(db_dir, exist_ok=True)
  return os.path.join(db_dir, "nemo.db")


def _connect(project_dir: str) -> sqlite3.Connection:
  path = _db_path(project_dir)
  conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
  conn.execute("PRAGMA journal_mode=WAL")
  conn.execute("PRAGMA busy_timeout=5000")
  conn.row_factory = sqlite3.Row
  return conn


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  chat_id TEXT UNIQUE,
  session_model TEXT DEFAULT '',
  last_checked TEXT DEFAULT '',
  activated_at TEXT DEFAULT '',
  operator_open_id TEXT DEFAULT '',
  bot_open_id TEXT DEFAULT '',
  need_mention INTEGER DEFAULT 0,
  autoapprove INTEGER DEFAULT 0,
  autoesc INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL,
  message_id TEXT DEFAULT '',
  source_message_id TEXT DEFAULT '',
  chat_id TEXT DEFAULT '',
  message_time TEXT DEFAULT '',
  text TEXT DEFAULT '',
  sent_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS working_state (
  session_id TEXT PRIMARY KEY,
  message_id TEXT DEFAULT '',
  card_id TEXT,
  created_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agent_sessions (
  chat_id TEXT NOT NULL,
  agent TEXT NOT NULL,
  endpoint_key TEXT NOT NULL DEFAULT '',
  sdk_session_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (chat_id, agent, endpoint_key)
);
CREATE TABLE IF NOT EXISTS model_effort (
  chat_id TEXT NOT NULL,
  agent TEXT NOT NULL,
  endpoint TEXT NOT NULL,
  model TEXT NOT NULL,
  effort TEXT NOT NULL,
  PRIMARY KEY (chat_id, agent, endpoint, model)
);
CREATE TABLE IF NOT EXISTS codex_upgrade_notices (
  chat_id TEXT NOT NULL,
  version_pair TEXT NOT NULL,
  message_id TEXT NOT NULL,
  remind_at REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (chat_id, version_pair)
);
CREATE TABLE IF NOT EXISTS armed_monitors (
  task_id TEXT PRIMARY KEY,
  chat_id TEXT NOT NULL DEFAULT '',
  description TEXT DEFAULT '',
  armed_at REAL DEFAULT 0
);
"""


_AGENT_SESSION_COLUMNS: dict[str, str] = {
  "claude": "claude_session_id",
  "codex": "codex_session_id",
  "opencode": "opencode_session_id",
  # claude-cli keeps its own slot: it's a distinct session id (a pty-driven
  # interactive transcript), not interchangeable with the SDK claude session.
  # The column is auto-created by the migration in _ensure_tables. Without this
  # entry, set/get_sdk_session_id silently no-op for claude-cli (default
  # endpoint), so a daemon restart could never resume the conversation.
  "claude-cli": "claude_cli_session_id",
  # Antigravity resumes by `--conversation <id>`; the id lives here so a
  # daemon restart continues the same conversation.
  "antigravity": "antigravity_session_id",
}


def _migrate_provider_to_agent(conn: sqlite3.Connection) -> None:
  """Rename the legacy ``provider_sessions`` table (and its ``provider``
  column) to the agent terminology. Idempotent: only runs when the old
  table is present and the new one isn't.
  """
  has_old = conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_sessions'"
  ).fetchone() is not None
  has_new = conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_sessions'"
  ).fetchone() is not None
  if not has_old:
    return
  if has_new:
    # Both present is a pathological state from an interrupted migration;
    # drop the freshly-created empty new table and let the rename retry.
    conn.execute("DROP TABLE agent_sessions")
  conn.execute("ALTER TABLE provider_sessions RENAME TO agent_sessions")
  conn.execute("ALTER TABLE agent_sessions RENAME COLUMN provider TO agent")


def _ensure_tables(conn: sqlite3.Connection) -> None:
  # Migration runs before CREATE TABLE IF NOT EXISTS so the new table
  # isn't accidentally created empty while the old one still holds data.
  _migrate_provider_to_agent(conn)
  conn.executescript(_SCHEMA)
  cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
  if "sdk_session_id" not in cols:
    # Legacy column from before per-agent session storage. New
    # captain-nemo no longer writes here, but the column is still added
    # to brand-new DBs so older captain-nemo can read them.
    conn.execute("ALTER TABLE sessions ADD COLUMN sdk_session_id TEXT DEFAULT ''")
  for col in _AGENT_SESSION_COLUMNS.values():
    if col not in cols:
      conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} TEXT DEFAULT ''")
  if "autoesc" not in cols:
    conn.execute("ALTER TABLE sessions ADD COLUMN autoesc INTEGER DEFAULT 0")
  # Deliberately NO backfill from the legacy column. The historical
  # `sdk_session_id` held whatever the most-recent daemon wrote
  # regardless of agent — a codex thread id can sit in there from
  # a previous codex run, and copying it into claude_session_id would
  # make the next claude daemon try to resume a codex thread.  The
  # claude SDK doesn't have the lazy-throw fallback the Codex adapter
  # does, so that surfaces as a silent subprocess exit-1 loop. Cheap
  # to lose one resume on upgrade; expensive to debug a wedged daemon.
  # CardKit entity id of the live working card (CARDKIT_PLAN.md Stage A).
  # NULL = legacy message-transport card. The entity itself is in-memory
  # only and cannot be reconstructed, so this column exists to TELL a
  # restarted daemon which transport produced the surviving card (and to
  # feed the recall/cleanup paths) — never to rebuild the entity. No
  # DEFAULT: existing rows read back as NULL, which is exactly "legacy".
  ws_cols = {row[1] for row in conn.execute("PRAGMA table_info(working_state)")}
  if "card_id" not in ws_cols:
    conn.execute("ALTER TABLE working_state ADD COLUMN card_id TEXT")
  conn.commit()


class Database:
  """Session-scoped database handle."""

  def __init__(self, project_dir: str):
    self._project_dir = project_dir
    self._conn = _connect(project_dir)
    _ensure_tables(self._conn)
    self._session_id: str | None = None

  @property
  def path(self) -> str:
    return _db_path(self._project_dir)

  def close(self) -> None:
    self._conn.close()

  # --- Sessions ---

  def activate(
    self,
    session_id: str,
    chat_id: str,
    model: str,
    *,
    operator_open_id: str = "",
    bot_open_id: str = "",
    need_mention: bool = False,
  ) -> None:
    self._session_id = session_id
    # Preserve resume state from the previous row for this chat — both
    # the legacy sdk_session_id (still read by old captain-nemo) and the
    # per-agent columns introduced in 0.3.87. INSERT OR REPLACE
    # rewrites every column to its DEFAULT, so we have to fish out the
    # current values and pass them through.
    agent_cols = list(_AGENT_SESSION_COLUMNS.values())
    old_cols = ["sdk_session_id", *agent_cols]
    select_cols = ", ".join(old_cols)
    old = self._conn.execute(
      f"SELECT {select_cols} FROM sessions WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    preserved = {col: ((old[col] or "") if old else "") for col in old_cols}

    insert_cols = [
      "session_id", "chat_id", "session_model", "activated_at",
      "operator_open_id", "bot_open_id", "need_mention",
    ] + old_cols
    placeholders = ", ".join(["?"] * len(insert_cols))
    self._conn.execute(
      f"""INSERT OR REPLACE INTO sessions ({", ".join(insert_cols)})
          VALUES ({placeholders})""",
      (session_id, chat_id, model, str(int(time.time() * 1000)),
       operator_open_id, bot_open_id, int(need_mention),
       *(preserved[col] for col in old_cols)),
    )
    self._conn.commit()

  def deactivate(self, session_id: str) -> str | None:
    # Keep the sessions row so sdk_session_id (codex thread / Claude SDK
    # session) survives clean shutdown and the next daemon's boot can
    # resume. The row's ownership fields are naturally overwritten by the
    # next activate() via INSERT OR REPLACE on the chat_id UNIQUE conflict.
    # Only working_state (per-session UI state) is ephemeral.
    row = self._conn.execute(
      "SELECT chat_id FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if not row:
      return None
    chat_id = row["chat_id"]
    self._conn.execute("DELETE FROM working_state WHERE session_id = ?", (session_id,))
    self._conn.commit()
    return chat_id

  def get_session(self, session_id: str) -> dict[str, object] | None:
    row = self._conn.execute(
      "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if not row:
      return None
    d = dict(row)
    d["need_mention"] = bool(d.get("need_mention"))
    d["autoapprove"] = bool(d.get("autoapprove"))
    d["autoesc"] = bool(d.get("autoesc"))
    return d

  def get_current_session(self) -> dict[str, object] | None:
    if not self._session_id:
      return None
    return self.get_session(self._session_id)

  def get_chat_owner(self, chat_id: str) -> str | None:
    row = self._conn.execute(
      "SELECT session_id FROM sessions WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    return row["session_id"] if row else None

  def get_model_effort(self, chat_id: str, agent: str, endpoint: str, model: str) -> str:
    row = self._conn.execute(
      "SELECT effort FROM model_effort WHERE chat_id=? AND agent=? AND endpoint=? AND model=?",
      (chat_id, agent, endpoint, model),
    ).fetchone()
    return row["effort"] if row else ""

  def set_model_effort(
    self, chat_id: str, agent: str, endpoint: str, model: str, effort: str,
  ) -> None:
    with self._conn:
      if effort:
        self._conn.execute(
          """INSERT INTO model_effort (chat_id, agent, endpoint, model, effort)
             VALUES (?, ?, ?, ?, ?)
             ON CONFLICT (chat_id, agent, endpoint, model)
             DO UPDATE SET effort=excluded.effort""",
          (chat_id, agent, endpoint, model, effort),
        )
      else:
        self._conn.execute(
          "DELETE FROM model_effort WHERE chat_id=? AND agent=? AND endpoint=? AND model=?",
          (chat_id, agent, endpoint, model),
        )

  def get_sdk_session_id(
    self, chat_id: str, agent: str, endpoint_key: str = "",
  ) -> str:
    """Look up the resume id for ``agent`` on ``chat_id``.

    Each agent kind (claude / codex / opencode / claude-cli / antigravity)
    keeps its own slot so
    switching agents on a chat doesn't try to feed a Claude UUID into
    Codex (or vice versa). Within one agent, ``endpoint_key`` further
    isolates sessions by upstream endpoint — switching e.g. from real
    Anthropic to DeepSeek's Anthropic-compatible gateway gives the new
    endpoint its own fresh session rather than replaying a transcript
    whose ``thinking`` blocks were signed by a different vendor (the
    Anthropic API rejects those with HTTP 400).

    ``endpoint_key`` is the upstream URL (``EndpointConfig.base_url``);
    ``""`` means the agent's default endpoint. Two presets pointing
    at the same gateway (e.g. ``deepseek-v4-pro`` and
    ``deepseek-v4-flash`` both at ``api.deepseek.com/anthropic``)
    deliberately share a session — they share signing keys so the
    history is replayable. Returns ``""`` if no resume target.
    """
    if _AGENT_SESSION_COLUMNS.get(agent) is None:
      return ""
    if endpoint_key == "":
      # Default endpoint stays in the per-agent column so older
      # captain-nemo readers (which predate agent_sessions) keep
      # working — they only ever knew the default endpoint anyway.
      col = _AGENT_SESSION_COLUMNS[agent]
      row = self._conn.execute(
        f"SELECT {col} FROM sessions WHERE chat_id = ?", (chat_id,)
      ).fetchone()
      return row[col] if row and row[col] else ""
    row = self._conn.execute(
      "SELECT sdk_session_id FROM agent_sessions "
      "WHERE chat_id = ? AND agent = ? AND endpoint_key = ?",
      (chat_id, agent, endpoint_key),
    ).fetchone()
    return row["sdk_session_id"] if row and row["sdk_session_id"] else ""

  def set_sdk_session_id(
    self, chat_id: str, sdk_session_id: str, agent: str,
    endpoint_key: str = "",
  ) -> None:
    """Persist the most recent SDK session id for ``agent`` on ``chat_id``.

    ``endpoint_key`` scopes the id to a specific upstream endpoint —
    see ``get_sdk_session_id`` for why. Unknown agent kinds are a silent
    no-op (matches pre-existing semantics).
    """
    if _AGENT_SESSION_COLUMNS.get(agent) is None:
      return
    if endpoint_key == "":
      col = _AGENT_SESSION_COLUMNS[agent]
      self._conn.execute(
        f"UPDATE sessions SET {col} = ? WHERE chat_id = ?",
        (sdk_session_id, chat_id),
      )
    else:
      self._conn.execute(
        "INSERT INTO agent_sessions "
        "(chat_id, agent, endpoint_key, sdk_session_id) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id, agent, endpoint_key) "
        "DO UPDATE SET sdk_session_id = excluded.sdk_session_id",
        (chat_id, agent, endpoint_key, sdk_session_id),
      )
    self._conn.commit()

  def set_autoapprove(self, chat_id: str, enabled: bool) -> None:
    self._conn.execute(
      "UPDATE sessions SET autoapprove = ? WHERE chat_id = ?",
      (int(enabled), chat_id),
    )
    self._conn.commit()

  def set_autoesc(self, chat_id: str, enabled: bool) -> None:
    self._conn.execute(
      "UPDATE sessions SET autoesc = ? WHERE chat_id = ?",
      (int(enabled), chat_id),
    )
    self._conn.commit()

  def codex_upgrade_notice(
    self, chat_id: str, version_pair: str,
  ) -> tuple[str, float] | None:
    row = self._conn.execute(
      "SELECT message_id, remind_at FROM codex_upgrade_notices "
      "WHERE chat_id = ? AND version_pair = ?", (chat_id, version_pair),
    ).fetchone()
    return (row["message_id"], row["remind_at"]) if row else None

  def save_codex_upgrade_notice(
    self, chat_id: str, version_pair: str, message_id: str, remind_at: float = 0,
  ) -> None:
    self._conn.execute(
      "INSERT OR REPLACE INTO codex_upgrade_notices "
      "(chat_id, version_pair, message_id, remind_at) VALUES (?, ?, ?, ?)",
      (chat_id, version_pair, message_id, remind_at),
    )
    self._conn.commit()

  # --- Messages ---

  def record_received(
    self, chat_id: str, text: str = "",
    source_message_id: str = "", message_time: str = "",
  ) -> None:
    self._conn.execute(
      """INSERT INTO messages (direction, chat_id, text,
         source_message_id, message_time, sent_at)
         VALUES ('received', ?, ?, ?, ?, ?)""",
      (chat_id, text, source_message_id, message_time, time.time()),
    )
    self._conn.commit()

  def record_sent(
    self, message_id: str, text: str = "", chat_id: str = "",
  ) -> None:
    self._conn.execute(
      """INSERT INTO messages (direction, message_id, chat_id, text, sent_at)
         VALUES ('sent', ?, ?, ?, ?)""",
      (message_id, chat_id, truncate_recorded_text(text), time.time()),
    )
    self._conn.commit()

  def lookup_parent_message(self, message_id: str) -> dict[str, object] | None:
    """Look up a past message by ID — matches both sent (message_id) and
    received (source_message_id) messages."""
    row = self._conn.execute(
      """SELECT * FROM messages
         WHERE message_id = ? OR source_message_id = ?
         ORDER BY id DESC LIMIT 1""",
      (message_id, message_id),
    ).fetchone()
    return dict(row) if row else None

  # --- Working state ---

  def set_working(self, session_id: str, message_id: str,
                  card_id: str | None = None) -> None:
    """Record the live working card for a session.

    ``card_id`` is the CardKit entity id when the card was sent through
    the entity transport; None (stored as NULL) means the legacy message
    transport. The explicit NULL — not an empty string — keeps "legacy"
    distinguishable from a card id in the getter, so a falsy value (a
    legacy ``CardRef`` carries ``card_id=""``) is normalised to NULL here
    rather than trusting every call site to remember.
    """
    self._conn.execute(
      """INSERT OR REPLACE INTO working_state
           (session_id, message_id, card_id, created_at)
         VALUES (?, ?, ?, ?)""",
      (session_id, message_id, card_id or None, time.time()),
    )
    self._conn.commit()

  def clear_working(self, session_id: str) -> None:
    self._conn.execute(
      "DELETE FROM working_state WHERE session_id = ?", (session_id,)
    )
    self._conn.commit()

  def get_working(self, session_id: str) -> str | None:
    row = self._conn.execute(
      "SELECT message_id FROM working_state WHERE session_id = ?", (session_id,)
    ).fetchone()
    return row["message_id"] if row else None

  def get_working_card_id(self, session_id: str) -> str | None:
    """The CardKit entity id of the live working card, None if legacy."""
    row = self._conn.execute(
      "SELECT card_id FROM working_state WHERE session_id = ?", (session_id,)
    ).fetchone()
    return row["card_id"] if row else None

  # --- Armed background monitors ---
  #
  # A Monitor is a child process of the CLI subprocess, so it dies with the
  # daemon — silently: nothing in the chat says the watch ended, while the
  # resumed session still remembers having armed it. Persisting the live ones
  # lets the next daemon tell the model they are gone instead of letting it
  # answer "还在盯着" from stale context.

  def record_monitor(
    self, chat_id: str, task_id: str, description: str = "",
  ) -> None:
    self._conn.execute(
      """INSERT OR REPLACE INTO armed_monitors
           (task_id, chat_id, description, armed_at)
         VALUES (?, ?, ?, ?)""",
      (task_id, chat_id, description, time.time()),
    )
    self._conn.commit()

  def clear_monitor(self, task_id: str) -> None:
    self._conn.execute(
      "DELETE FROM armed_monitors WHERE task_id = ?", (task_id,)
    )
    self._conn.commit()

  def clear_monitors(self, chat_id: str) -> None:
    """Forget every recorded Monitor for ``chat_id``.

    Used on reconnect (/clear, /model, /effort, stale-leak recovery): the
    CLI that owned those child processes is closed, so none of them is live
    any more and a later restart must not announce them as lost watches.
    """
    self._conn.execute(
      "DELETE FROM armed_monitors WHERE chat_id = ?", (chat_id,)
    )
    self._conn.commit()

  def take_stale_monitors(self, chat_id: str) -> list[tuple[str, str]]:
    """Return AND delete the monitors a previous daemon left behind.

    Anything still recorded at startup belongs to a process that is gone —
    its task ids are meaningless to the new CLI session, so keeping them
    would only make every later startup re-announce the same dead task.
    """
    rows = self._conn.execute(
      "SELECT task_id, description FROM armed_monitors WHERE chat_id = ?",
      (chat_id,),
    ).fetchall()
    if rows:
      self._conn.execute(
        "DELETE FROM armed_monitors WHERE chat_id = ?", (chat_id,)
      )
      self._conn.commit()
    return [(row["task_id"], row["description"] or "") for row in rows]
