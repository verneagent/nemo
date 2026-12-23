"""Tests for nemo.fork_workspace — the writable `/fork` isolation.

Real git repos in tmp dirs (no mocking): the point of the module is what
actually happens on disk, and every guarantee below is a filesystem one.
"""

import os
import subprocess
from pathlib import Path

from nemo import fork_workspace
from nemo.claude_agent import _build_fork_write_guard
from nemo.coding_agent import ForkWorkspaceSpec
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny


def _clean_env() -> dict:
  # The test's own git calls are nested ones too: under `git commit`'s hook
  # GIT_INDEX_FILE/GIT_DIR point at the OUTER repo, and every tmp repo then
  # fails with "index file open failed: Not a directory".
  return {k: v for k, v in os.environ.items()
          if k not in fork_workspace._GIT_ENV_LEAKS}


def _conftest_scrubs_git_leaks(src: str) -> bool:
  """True iff the conftest source strips fork_workspace._GIT_ENV_LEAKS."""
  return "_GIT_ENV_LEAKS" in src


def test_the_global_conftest_scrubs_git_env_leaks():
  """The autouse _hermetic_env fixture must strip the git env leaks.

  Under a worktree's pre-commit hook every test subprocess inherits
  GIT_DIR/GIT_INDEX_FILE pointing at the OUTER repo; without the global
  scrub a bare `git -C <tmp>` operates on it (2026-12-11: the worktree
  index was truncated and the main checkout's config got core.bare=true).
  """
  conftest = Path(__file__).resolve().parent / "conftest.py"
  assert _conftest_scrubs_git_leaks(conftest.read_text())


def test_control_a_conftest_without_the_scrub_fails_the_guard():
  pre_fix = '"""conftest that only strips ANTHROPIC_/NEMO_ vars"""'
  assert not _conftest_scrubs_git_leaks(pre_fix)


def _git(cwd, *args: str, check: bool = True) -> str:
  done = subprocess.run(
    ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
    capture_output=True, text=True, env=_clean_env())
  if check and done.returncode != 0:
    raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
  return done.stdout


def _repo(tmp_path) -> Path:
  repo = tmp_path / "repo"
  repo.mkdir()
  _git(repo, "init", "-q")
  (repo / "a.txt").write_text("one\n", encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", "init")
  return repo


def _root(tmp_path) -> str:
  return str(tmp_path / "forks")


def test_worktree_snapshot_has_the_current_working_tree(tmp_path):
  """The fork sees the files as the user has them RIGHT NOW — uncommitted
  edits and untracked files included — not as of the last commit."""
  repo = _repo(tmp_path)
  (repo / "a.txt").write_text("two\n", encoding="utf-8")       # uncommitted
  (repo / "new.txt").write_text("brand new\n", encoding="utf-8")  # untracked

  ws = fork_workspace.create(str(repo), _root(tmp_path), "f1")

  assert ws.branch == "nemo/fork-f1"
  assert Path(ws.path, "a.txt").read_text() == "two\n"
  assert Path(ws.path, "new.txt").read_text() == "brand new\n"
  # The snapshot is independent: later project edits don't leak into it.
  (repo / "a.txt").write_text("three\n", encoding="utf-8")
  assert Path(ws.path, "a.txt").read_text() == "two\n"


def test_baseline_files_are_not_reported_as_the_fork_s_changes(tmp_path):
  """The snapshot's starting state (including untracked files copied in) is a
  baseline commit, so the close report lists only what the fork actually did
  and the fork starts from a clean `git status`."""
  repo = _repo(tmp_path)
  (repo / "pre_existing.py").write_text("already here\n", encoding="utf-8")
  (repo / "a.txt").write_text("uncommitted edit\n", encoding="utf-8")

  ws = fork_workspace.create(str(repo), _root(tmp_path), "f10")

  assert Path(ws.path, "pre_existing.py").exists()
  # `git status` is clean at the start: uncommitted work is committed into
  # the baseline rather than looking like the fork's own pending edit.
  assert _git(ws.path, "status", "--porcelain").strip() == ""
  # And with no fork edits, the close report has nothing to claim.
  assert ws.commit("nothing happened") is False
  assert ws.changed_files() == []
  ws.cleanup()
  assert ws.branch == "", "an untouched branch is dropped, not left behind"


def test_the_project_directory_is_never_the_writable_path(tmp_path):
  """The invariant the whole design rests on: cwd is the snapshot, and the
  project is not one of the extra writable roots."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "f2")
  assert os.path.realpath(ws.path) != os.path.realpath(str(repo))
  assert os.path.realpath(str(repo)) not in {
    os.path.realpath(d) for d in ws.add_dirs}
  # Extra roots exist only for git metadata (they hold no working tree).
  for extra in ws.add_dirs:
    assert Path(extra).name == ".git" or ".git" in Path(extra).parts


def test_commit_reports_changes_and_cleanup_keeps_the_branch(tmp_path):
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "f3")
  Path(ws.path, "c.txt").write_text("hello\n", encoding="utf-8")
  Path(ws.path, "a.txt").write_text("edited by fork\n", encoding="utf-8")

  assert ws.commit("fork work") is True
  assert sorted(ws.changed_files()) == ["a.txt", "c.txt"]

  # A second commit with nothing staged is a no-op, not an error.
  assert ws.commit("again") is False

  kept = ws.cleanup()
  assert kept == ""
  assert not os.path.exists(ws.path), "the worktree dir is released"
  # ...but the branch — which IS the fork's output — survives.
  assert _git(repo, "show", "nemo/fork-f3:c.txt") == "hello\n"


def test_cleanup_keeps_a_worktree_that_still_has_uncommitted_work(tmp_path):
  """Losing a fork's work silently is worse than leaking a directory: if the
  commit did not happen, cleanup refuses to delete anything."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "f4")
  Path(ws.path, "unsaved.txt").write_text("do not lose me\n", encoding="utf-8")

  kept = ws.cleanup()

  assert kept == ws.path
  assert Path(ws.path, "unsaved.txt").read_text() == "do not lose me\n"


def test_a_non_git_project_is_refused(tmp_path):
  """No plain-copy backend: a writable fork runs on a branch, so a directory
  with no repository cannot host one. The caller falls back to /consult."""
  import pytest

  src = tmp_path / "plain"
  src.mkdir()
  (src / "x.txt").write_text("x\n", encoding="utf-8")

  with pytest.raises(fork_workspace.ForkWorkspaceError) as err:
    fork_workspace.create(str(src), _root(tmp_path), "f5")

  assert "not a git repository" in str(err.value)
  assert not os.path.exists(str(tmp_path / "forks" / "f5"))


def test_an_unborn_repo_is_refused(tmp_path):
  """`git init` with no commit has no base to branch from."""
  import pytest

  repo = tmp_path / "empty"
  repo.mkdir()
  _git(repo, "init", "-q")
  (repo / "seed.txt").write_text("seed\n", encoding="utf-8")

  with pytest.raises(fork_workspace.ForkWorkspaceError) as err:
    fork_workspace.create(str(repo), _root(tmp_path), "f6")

  assert "could not create a git worktree" in str(err.value)


def test_a_fork_root_inside_the_project_is_refused(tmp_path):
  """Forking from a directory that CONTAINS the fork root (the default root is
  ~/.nemo/forks/<chat>, so this is the home-directory case) would copy the
  destination into itself: `cp -R` recurses until the path is too long. It must
  be refused before anything is written."""
  import pytest

  repo = _repo(tmp_path)
  root = str(repo / "forks")

  with pytest.raises(fork_workspace.ForkWorkspaceError) as err:
    fork_workspace.create(str(repo), root, "f11")

  assert "inside the project" in str(err.value)
  assert not os.path.exists(root), "nothing may be created before the check"


def test_a_project_inside_the_fork_root_is_refused(tmp_path):
  """The other direction is worse: `sweep` deletes unrecognised leftovers under
  the root, so a root that contains the project could destroy it."""
  import pytest

  repo = _repo(tmp_path)
  root = str(tmp_path)  # the project (tmp_path/repo) lives inside this root

  with pytest.raises(fork_workspace.ForkWorkspaceError) as err:
    fork_workspace.create(str(repo), root, "f12")

  assert "contains the project directory" in str(err.value)


def test_an_oversized_project_is_refused_before_any_copy(tmp_path, monkeypatch):
  """A snapshot walks the whole tree; a directory with an unbounded number of
  files (a home dir is >1M) is refused with the counts instead of filling the
  disk."""
  import pytest

  src = tmp_path / "big"
  src.mkdir()
  for i in range(5):
    (src / f"{i}.txt").write_text("x", encoding="utf-8")
  monkeypatch.setattr(fork_workspace, "MAX_SNAPSHOT_FILES", 3)

  with pytest.raises(fork_workspace.ForkWorkspaceError) as err:
    fork_workspace.create(str(src), _root(tmp_path), "f13")

  assert "too large to snapshot" in str(err.value)
  assert not os.path.exists(str(tmp_path / "forks" / "f13"))


def test_control_without_the_guard_the_overlapping_root_would_be_used(
  tmp_path,
):
  """Permanent control: the refusals above come from `_refuse_unsafe_snapshot`.
  Patch it out and the same overlapping root produces a workspace."""
  from unittest import mock

  import nemo.fork_workspace as fw

  repo = _repo(tmp_path)
  root = str(repo / "forks")

  with mock.patch.object(fw, "_refuse_unsafe_snapshot", return_value=None):
    ws = fw.create(str(repo), root, "f14")

  assert ws.path.startswith(root)


def test_sweep_reclaims_stale_worktrees_after_committing_them(tmp_path):
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "f7")
  Path(ws.path, "uncommitted.txt").write_text("keep me\n", encoding="utf-8")

  fork_workspace.sweep(_root(tmp_path))

  # The worktree is gone but its work was committed to the branch first.
  assert not os.path.exists(ws.path)
  assert _git(repo, "show", "nemo/fork-f7:uncommitted.txt") == "keep me\n"


def test_sweep_removes_a_leftover_it_cannot_account_for(tmp_path):
  """Nothing but a worktree is ever created under the root, so anything else
  is junk (a half-written dir, a stray file) and must not accumulate."""
  root = tmp_path / "forks"
  stray = root / "stray1"
  stray.mkdir(parents=True)
  (stray / "x.txt").write_text("junk\n", encoding="utf-8")

  fork_workspace.sweep(str(root))

  assert not os.path.exists(stray)


# -- adapter wiring ---------------------------------------------------------


def _fork_options(tmp_path, workspace: ForkWorkspaceSpec | None):
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._read_only = True
  agent._workspace = workspace
  agent._scratch_dir = str(tmp_path / "scratch")
  os.makedirs(agent._scratch_dir, exist_ok=True)
  agent._fork_parent_id = ""
  agent._credentials = {"app_id": "a", "app_secret": "b"}
  agent._chat_id = "oc_test"
  agent._db = None
  agent._channel = None
  agent._permission_mode = "bypassPermissions"
  agent._system_prompt = ""
  agent._endpoint = EndpointConfig()
  agent._project_dir = str(tmp_path / "repo")
  agent._model = "m"
  agent._effort = ""
  agent._watch_armer = None
  agent._host_loop = None
  # _build_env asks _db_path for the chat DB; keep it inside tmp_path so the
  # test never touches ~/.nemo (which is sandbox-restricted under pytest).
  from unittest import mock
  with mock.patch("nemo.db._db_path",
                  return_value=str(tmp_path / "chat.sqlite")):
    return agent._build_fork_options(str(tmp_path / "repo"), "m")


def test_a_writable_fork_runs_in_its_workspace_with_write_tools(tmp_path):
  project = str(tmp_path / "repo")
  ws_path = str(tmp_path / "forks" / "f9")
  git_dir = str(tmp_path / "repo" / ".git")
  os.makedirs(ws_path)
  os.makedirs(git_dir)
  spec = ForkWorkspaceSpec(
    path=ws_path, branch="nemo/fork-f9", add_dirs=(git_dir,))

  opts = _fork_options(tmp_path, spec)

  assert opts.cwd == ws_path, "the fork must never run in the project"
  assert list(getattr(opts, "add_dirs", [])) == [git_dir]
  # The project is reference-only: named in the prompt, never writable.
  assert project not in (opts.cwd, *getattr(opts, "add_dirs", []))
  # File edits are permission-gated (not OS-sandboxed like Bash), so they are
  # NOT pre-approved and the fork must run in `default` mode for the guard to
  # be consulted at all.
  assert opts.permission_mode == "default"
  assert opts.can_use_tool is not None
  assert "Write" not in opts.allowed_tools
  assert "Write" not in opts.disallowed_tools


def test_a_default_branch_inherits_the_parent_sessions_settings(tmp_path):
  """`/fork` inherits the main session (user, 2026-12-13: "Fork 出来的
  session 里无法突破沙箱"). The main turn runs `bypassPermissions` with no OS
  sandbox, so a branch does too: no sandbox, no edit guard, the same settings
  sources, and the file mutators available. Isolation is the opt-in
  (`--isolated`), not the default."""
  ws_path = str(tmp_path / "forks" / "f9")
  os.makedirs(ws_path)
  spec = ForkWorkspaceSpec(
    path=ws_path, branch="nemo/fork-f9", full_access=True)

  opts = _fork_options(tmp_path, spec)

  # NO sandbox key at all, like the main turn. `{"enabled": False}` would be
  # turned into inline `--settings` by the SDK and OVERRIDE a project/user
  # `sandbox.enabled: true`, so a branch would run unsandboxed while its
  # settings-sandboxed parent did not.
  assert opts.sandbox is None
  assert opts.permission_mode == "bypassPermissions"
  assert opts.can_use_tool is None
  assert opts.setting_sources == ["user", "project"]
  assert "Write" in opts.allowed_tools and "Edit" in opts.allowed_tools
  # Capability parity with the chat: skills and MCP tools, minus the ones
  # that need a UI or a nested agent the branch cannot own.
  assert "Skill" in opts.allowed_tools and "mcp__*" in opts.allowed_tools
  assert "Agent" in opts.disallowed_tools
  assert "AskUserQuestion" in opts.disallowed_tools
  assert "Skill" not in opts.disallowed_tools
  assert "FORK MODE — writable branch inheriting this session's settings" in (
    opts.system_prompt["append"])


def test_the_options_log_reports_the_confinement_they_actually_carry(
    tmp_path, caplog):
  """Pin the text `e2e --fork` greps.

  `mode=` (logged by ForkManager) reports the FLAG the user typed; this line
  reports what the SDK options carry. That is what makes the live phase able
  to catch a regression that keeps the flag but drops the sandbox key — the
  unit-level control below proves the options, this proves the line the e2e
  reads cannot silently stop describing them.
  """
  import logging
  ws_path = str(tmp_path / "forks" / "f9")
  os.makedirs(ws_path)
  inherit = ForkWorkspaceSpec(
    path=ws_path, branch="nemo/fork-f9", full_access=True)
  with caplog.at_level(logging.INFO, logger="nemo.claude_agent"):
    _fork_options(tmp_path, inherit)
  assert ("fork confinement: sandbox=inherited "
          "permission=bypassPermissions settings=user,project") in caplog.text

  caplog.clear()
  isolated = ForkWorkspaceSpec(path=ws_path, branch="nemo/fork-f9")
  with caplog.at_level(logging.INFO, logger="nemo.claude_agent"):
    _fork_options(tmp_path, isolated)
  assert ("fork confinement: sandbox=on "
          "permission=default settings=none") in caplog.text


def test_control_without_full_access_the_writable_fork_stays_isolated(tmp_path):
  """Control for the test above: the same spec WITHOUT `full_access` keeps
  the OS sandbox + edit guard, so the default really is what changed."""
  ws_path = str(tmp_path / "forks" / "f9")
  os.makedirs(ws_path)
  spec = ForkWorkspaceSpec(path=ws_path, branch="nemo/fork-f9")

  opts = _fork_options(tmp_path, spec)

  assert opts.sandbox == {"enabled": True, "autoAllowBashIfSandboxed": True}
  assert opts.permission_mode == "default"
  assert opts.can_use_tool is not None


def test_the_write_guard_confines_edits_to_the_workspace(tmp_path):
  """The load-bearing rule: Write/Edit may target the workspace and nothing
  else — most importantly not the main project."""
  import asyncio as _asyncio

  project = str(tmp_path / "repo")
  ws_path = str(tmp_path / "forks" / "f9")
  os.makedirs(project)
  os.makedirs(ws_path)
  guard = _build_fork_write_guard(ws_path, project)

  def check(tool, **fields):
    return _asyncio.run(guard(tool, fields, None))

  # Inside the workspace: allowed.
  assert isinstance(check("Write", file_path=str(Path(ws_path, "a.py"))),
                    PermissionResultAllow)
  assert isinstance(check("Edit", file_path=str(Path(ws_path, "a.py"))),
                    PermissionResultAllow)
  # Inside the MAIN project: denied, with an explanation.
  denied = check("Write", file_path=str(Path(project, "a.py")))
  assert isinstance(denied, PermissionResultDeny)
  assert ws_path in denied.message
  # A traversal out of the workspace is denied even though it starts with it.
  assert isinstance(
    check("Edit", file_path=f"{ws_path}/../escape.txt"), PermissionResultDeny)
  # Anywhere else on disk: denied.
  assert isinstance(check("Write", file_path="/etc/passwd"),
                    PermissionResultDeny)
  # Non-write tools pass straight through.
  assert isinstance(check("Read", file_path=str(Path(project, "a.py"))),
                    PermissionResultAllow)
  # An unparseable target fails closed.
  assert isinstance(check("Write"), PermissionResultDeny)


def test_control_without_the_path_guard_a_project_write_would_go_through(
  tmp_path,
):
  """Permanent control for the guard: the denial above comes from
  `_build_fork_write_guard`, not from some other layer. Patch the guard out
  of the options builder and the same project write is allowed."""
  import asyncio as _asyncio
  from unittest import mock

  import nemo.claude_agent as ca

  project = str(tmp_path / "repo")
  ws_path = str(tmp_path / "forks" / "f9")
  os.makedirs(project)
  os.makedirs(ws_path)
  spec = ForkWorkspaceSpec(path=ws_path)

  async def _allow_everything(*_a, **_k):
    return PermissionResultAllow()

  with mock.patch.object(ca, "_build_fork_write_guard",
                         return_value=_allow_everything):
    opts = _fork_options(tmp_path, spec)

  result = _asyncio.run(
    opts.can_use_tool("Write", {"file_path": f"{project}/a.py"}, None))
  assert isinstance(result, PermissionResultAllow)


def test_control_without_a_workspace_the_fork_stays_read_only(tmp_path):
  """Control for the test above: both the cwd and the write policy are
  driven by the workspace actually being passed (drop it and the old
  read-only fork comes back)."""
  opts = _fork_options(tmp_path, None)

  assert opts.cwd == str(tmp_path / "scratch")
  assert opts.permission_mode == "bypassPermissions"
  assert getattr(opts, "can_use_tool", None) is None
  assert "Write" not in opts.allowed_tools
  assert "Write" in opts.disallowed_tools


# -- merge / discard of a closed fork's branch -------------------------------


def test_merge_branch_brings_the_fork_s_commit_into_the_current_branch(tmp_path):
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m1")
  Path(ws.path, "a.txt").write_text("from the fork\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()  # what close() does: branch survives, worktree released
  home = fork_workspace.head_target(str(repo))

  target = fork_workspace.merge_branch(str(repo), "nemo/fork-m1", home)

  assert target == home, "reports the branch it merged into"
  assert _git(repo, "show", "HEAD:a.txt") == "from the fork\n"
  # The merge commit names the branch, so history explains where it came from.
  assert "nemo/fork-m1" in _git(repo, "log", "-1", "--format=%s")


def test_merge_syncs_the_target_into_the_fork_before_landing(tmp_path):
  repo = _repo(tmp_path)
  _git(repo, "branch", "-m", "release")
  _git(repo, "config", "branch.release.mergeOptions", "--no-commit")
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m-sync")
  Path(ws.path, "a.txt").write_text("fork change\n", encoding="utf-8")
  ws.commit("fork work")
  fork_tip = _git(repo, "rev-parse", ws.branch).strip()
  (repo / "release.txt").write_text("target change\n", encoding="utf-8")
  _git(repo, "add", "release.txt")
  _git(repo, "commit", "-qm", "advance target")
  target_tip = _git(repo, "rev-parse", "HEAD").strip()
  worktrees = _git(repo, "worktree", "list", "--porcelain").splitlines()

  assert fork_workspace.merge_branch(str(repo), ws.branch, "release") == "release"

  assert _git(repo, "rev-parse", "HEAD^1").strip() == target_tip
  # The landing's second parent is the sync, with the fork as its first parent.
  assert _git(repo, "rev-parse", "HEAD^2^1").strip() == fork_tip
  assert _git(repo, "rev-parse", "HEAD^2^2").strip() == target_tip
  assert _git(repo, "show", "HEAD:a.txt") == "fork change\n"
  assert _git(repo, "show", "HEAD:release.txt") == "target change\n"
  updated_worktrees = _git(repo, "worktree", "list", "--porcelain").splitlines()
  assert [line for line in updated_worktrees if line.startswith("worktree ")] == [
    line for line in worktrees if line.startswith("worktree ")]


def test_a_merge_refuses_a_named_target_that_moved(tmp_path):
  """The card named a branch; the checkout moved before the click. Merging
  into the branch the user did not pick is silent surprise, so the guarded
  call refuses (and nothing is touched)."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m4")
  Path(ws.path, "a.txt").write_text("from the fork\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()
  home = fork_workspace.head_target(str(repo))
  _git(repo, "checkout", "-q", "-b", "other")

  try:
    fork_workspace.merge_branch(str(repo), "nemo/fork-m4", home)
  except fork_workspace.ForkWorkspaceError as e:
    assert home in str(e) and "other" in str(e)
  else:
    raise AssertionError("a moved target must be refused")
  # The refusal changed nothing: neither branch moved.
  assert _git(repo, "show", "other:a.txt") == "one\n"
  assert _git(repo, "show", "nemo/fork-m4:a.txt") == "from the fork\n"


def test_a_merge_refuses_a_card_that_names_no_destination(tmp_path):
  """A "" target means the checkout could not be read when the card was made.
  Merging anyway would land the branch wherever the click happened to be —
  the surprise the target rules out — so it is a refusal, not a fallback."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m5")
  Path(ws.path, "a.txt").write_text("from the fork\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()

  try:
    fork_workspace.merge_branch(str(repo), "nemo/fork-m5", "")
  except fork_workspace.ForkWorkspaceError as e:
    assert "does not name" in str(e)
  else:
    raise AssertionError("an unnamed destination must be refused")
  assert _git(repo, "show", "nemo/fork-m5:a.txt") == "from the fork\n"


def test_a_detached_card_is_verified_against_the_commit(tmp_path):
  """A detached close card promises a COMMIT, not a branch name. It merges
  only while that commit is still checked out; once HEAD moves the click is
  refused instead of merging into the new position."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m6")
  Path(ws.path, "a.txt").write_text("from the fork\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()
  _git(repo, "checkout", "-q", "--detach")
  promised = fork_workspace.head_target(str(repo))
  assert promised.startswith(fork_workspace.DETACHED_TARGET_PREFIX)

  # Move the detached checkout on: the card's promise no longer holds.
  (repo / "a.txt").write_text("moved on\n", encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", "detached moved")
  try:
    fork_workspace.merge_branch(str(repo), "nemo/fork-m6", promised)
  except fork_workspace.ForkWorkspaceError as e:
    assert "moved" in str(e)
  else:
    raise AssertionError("a moved detached checkout must be refused")
  assert (repo / "a.txt").read_text() == "moved on\n"

  # Back on the promised commit, the same call merges.
  _git(repo, "checkout", "-q", promised[
    len(fork_workspace.DETACHED_TARGET_PREFIX):])
  target = fork_workspace.merge_branch(str(repo), "nemo/fork-m6", promised)
  assert target.startswith("detached HEAD")
  assert (repo / "a.txt").read_text() == "from the fork\n"


def test_a_merge_over_uncommitted_edits_is_refused_and_changes_nothing(
  tmp_path,
):
  """The user's own uncommitted edits in a file the merge writes is a REFUSAL,
  not something the daemon quietly stashes for them. The checkout is left
  byte-for-byte as it was — no stash, no partial merge, HEAD unmoved — because
  the fork (its worktree included) is still in place, so the user can resolve
  it themselves and click Merge again."""
  repo = _repo(tmp_path)
  lines = [f"line{i}\n" for i in range(1, 21)]
  (repo / "a.txt").write_text("".join(lines), encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", "lines")
  head = _git(repo, "rev-parse", "HEAD").strip()

  ws = fork_workspace.create(str(repo), _root(tmp_path), "m7")
  Path(ws.path, "a.txt").write_text(
    "".join(lines[:-1] + ["fork last line\n"]), encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()

  # The user has an UNCOMMITTED edit in the same file the merge would write.
  dirty = "user first line\n" + "".join(lines[1:])
  (repo / "a.txt").write_text(dirty, encoding="utf-8")
  _git(repo, "config", "merge.autostash", "true")

  try:
    fork_workspace.merge_branch(
      str(repo), "nemo/fork-m7", fork_workspace.head_target(str(repo)))
  except fork_workspace.ForkWorkspaceError as e:
    assert "overwritten" in str(e)
  else:
    raise AssertionError("a dirty checkout must be refused, not merged over")

  assert (repo / "a.txt").read_text() == dirty, "the user's edit is untouched"
  assert _git(repo, "rev-parse", "HEAD").strip() == head, "HEAD unmoved"
  assert _git(repo, "stash", "list").strip() == "", "nothing was stashed"
  assert _git(repo, "status", "--porcelain").strip() == "M a.txt", "no half-merge"
  # The branch still holds the fork's work, so a retry after the user resolves
  # it lands the same thing.
  assert _git(repo, "log", "--format=%s", "-1", "nemo/fork-m7").strip() == (
    "fork work")


def test_a_merge_blocked_by_an_untracked_file_is_refused_not_stashed(tmp_path):
  """`git stash` does not capture untracked files, so that block must stay a
  refusal (with git's message) instead of a stash that would not help."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m10")
  Path(ws.path, "new.txt").write_text("fork file\n", encoding="utf-8")
  ws.commit("fork adds a file")
  ws.cleanup()
  (repo / "new.txt").write_text("user's untracked file\n", encoding="utf-8")

  try:
    fork_workspace.merge_branch(
      str(repo), "nemo/fork-m10", fork_workspace.head_target(str(repo)))
  except fork_workspace.ForkWorkspaceError as e:
    assert "untracked working tree files" in str(e)
  else:
    raise AssertionError("an untracked collision must be refused")
  assert _git(repo, "stash", "list").strip() == ""
  assert (repo / "new.txt").read_text() == "user's untracked file\n"


def test_a_fork_merge_preserves_a_merge_already_in_progress(tmp_path):
  repo = _repo(tmp_path)
  home = fork_workspace.head_target(str(repo))
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m-in-progress")
  Path(ws.path, "a.txt").write_text("fork version\n", encoding="utf-8")
  ws.commit("fork work")
  _git(repo, "checkout", "-qb", "user-work")
  (repo / "user.txt").write_text("user work\n", encoding="utf-8")
  _git(repo, "add", "user.txt")
  _git(repo, "commit", "-qm", "user work")
  _git(repo, "checkout", "-q", home)
  _git(repo, "merge", "--no-commit", "--no-ff", "user-work")
  pending = _git(repo, "rev-parse", "MERGE_HEAD")
  status = _git(repo, "status", "--porcelain")

  try:
    fork_workspace.merge_branch(str(repo), ws.branch, home)
  except fork_workspace.ForkWorkspaceError as e:
    assert "merge already in progress" in str(e)
  else:
    raise AssertionError("the user's existing merge must be preserved")

  assert _git(repo, "rev-parse", "MERGE_HEAD") == pending
  assert _git(repo, "status", "--porcelain") == status
  assert (repo / "user.txt").read_text() == "user work\n"


def test_a_retried_merge_is_a_no_op_and_leaves_the_tree_alone(tmp_path):
  """A second click (or a hand merge) must not run a stash/merge/pop cycle
  over the user's working copy just to discover there is nothing to do."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m11")
  Path(ws.path, "a.txt").write_text("from the fork\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()
  home = fork_workspace.head_target(str(repo))
  fork_workspace.merge_branch(str(repo), "nemo/fork-m11", home)

  (repo / "b.txt").write_text("dirty after the merge\n", encoding="utf-8")
  target = fork_workspace.merge_branch(str(repo), "nemo/fork-m11", home)
  assert target == home
  assert _git(repo, "stash", "list").strip() == ""
  assert (repo / "b.txt").read_text() == "dirty after the merge\n"


def test_a_conflicting_merge_is_aborted_and_the_branch_survives(tmp_path):
  """A merge that cannot be completed must not leave a half-merged checkout:
  the user's tree is restored and the fork's work stays on its branch."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "m2")
  Path(ws.path, "a.txt").write_text("fork version\n", encoding="utf-8")
  ws.commit("fork work")
  # Diverge the main branch on the same line.
  (repo / "a.txt").write_text("main version\n", encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", "main edit")
  target_tip = _git(repo, "rev-parse", "HEAD").strip()
  fork_tip = _git(repo, "rev-parse", ws.branch).strip()
  worktrees = _git(repo, "worktree", "list", "--porcelain")

  try:
    fork_workspace.merge_branch(
      str(repo), "nemo/fork-m2", fork_workspace.head_target(str(repo)))
  except fork_workspace.ForkWorkspaceError as e:
    assert "could not sync" in str(e)
    assert "conflict" in str(e).lower()
  else:
    raise AssertionError("a conflicting merge must raise")

  # Aborted: clean tree, no MERGE_HEAD, main edit intact.
  assert _git(repo, "status", "--porcelain") == ""
  assert not (repo / ".git" / "MERGE_HEAD").exists()
  assert (repo / "a.txt").read_text() == "main version\n"
  # The fork's work is still on its branch.
  assert _git(repo, "rev-parse", "HEAD").strip() == target_tip
  assert _git(repo, "rev-parse", ws.branch).strip() == fork_tip
  assert _git(repo, "show", "nemo/fork-m2:a.txt") == "fork version\n"
  assert _git(ws.path, "status", "--porcelain") == ""
  assert _git(repo, "worktree", "list", "--porcelain") == worktrees


def test_drop_branch_deletes_a_closed_fork_s_branch(tmp_path):
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "d1")
  Path(ws.path, "a.txt").write_text("wasted work\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()

  assert fork_workspace.drop_branch(str(repo), "nemo/fork-d1") == "nemo/fork-d1"
  branches = _git(repo, "branch", "--list", "nemo/fork-d1")
  assert branches.strip() == ""


def test_merge_and_drop_refuse_a_branch_that_is_not_a_fork_branch(tmp_path):
  """The project+branch arrive in a card-action token, and anyone who can
  post an interactive card can craft one. Without the namespace check a
  click could merge or delete `main` (or any branch) in any repo the daemon
  can reach."""
  repo = _repo(tmp_path)
  _git(repo, "branch", "release")
  home = fork_workspace.head_target(str(repo))
  for name, call in (
      ("drop_branch", lambda: fork_workspace.drop_branch(str(repo), "release")),
      ("merge_branch",
       lambda: fork_workspace.merge_branch(str(repo), "release", home))):
    try:
      call()
    except fork_workspace.ForkWorkspaceError as e:
      assert "not a fork branch" in str(e)
    else:
      raise AssertionError(f"{name} must refuse a non-fork branch")
  assert _git(repo, "branch", "--list", "release").strip(), (
    "the refused branch must still exist")


def test_drop_and_merge_refuse_a_branch_that_no_longer_exists(tmp_path):
  """Clicking the button twice (or after a manual delete) must be reported,
  not crashed on."""
  repo = _repo(tmp_path)
  home = fork_workspace.head_target(str(repo))
  for name, call in (
      ("drop_branch",
       lambda: fork_workspace.drop_branch(str(repo), "nemo/fork-gone")),
      ("merge_branch",
       lambda: fork_workspace.merge_branch(str(repo), "nemo/fork-gone", home))):
    try:
      call()
    except fork_workspace.ForkWorkspaceError as e:
      assert "no longer exists" in str(e)
    else:
      raise AssertionError(f"{name} must refuse a missing branch")


# -- containment + lifecycle details ----------------------------------------


def test_a_fork_may_not_write_the_repos_hooks_or_config(tmp_path):
  """The extra writable git roots are metadata only. `.git/hooks` and
  `.git/config` are deliberately excluded: writing either is planting code
  (or redirecting it) that the user's real repo would run later."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "w1")
  roots = {os.path.realpath(d) for d in ws.add_dirs}
  git = os.path.realpath(repo / ".git")
  assert git not in roots, "the whole .git must never be a writable root"
  assert os.path.join(git, "hooks") not in roots
  assert os.path.join(git, "config") not in roots
  # What IS granted: this worktree's OWN git dir (its index lives there).
  assert any("/worktrees/" in d for d in roots), roots


def test_a_fork_cannot_rewrite_the_repos_shared_refs(tmp_path):
  """The repo's shared `objects`/`refs`/`logs` are the user's history, not
  the snapshot's. Granting them would let a fork run
  `git update-ref refs/heads/main` (or delete a real branch) from its own
  sandbox; reads still work, so status/diff/log need nothing more. The
  daemon commits on close, so the fork never needs to stage."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "r1")
  git = os.path.realpath(repo / ".git")
  shared = [os.path.join(git, sub) for sub in ("objects", "refs", "logs")]
  for extra in ws.add_dirs:
    real = os.path.realpath(extra)
    for blocked in shared:
      assert real != blocked and not real.startswith(blocked + os.sep), (
        f"{real} must not be a writable git root")
  ws.cleanup()


def test_a_fork_snapshot_survives_a_host_with_no_git_identity(tmp_path,
                                                              monkeypatch):
  """`git stash create` is a commit, so it needs a committer identity. On a
  host with no global user.name it exits non-zero; silently falling back to
  HEAD then hands the fork a snapshot that is missing exactly the edits the
  user has in front of them."""
  repo = _repo(tmp_path)
  (repo / "a.txt").write_text("uncommitted edit\n", encoding="utf-8")
  home = tmp_path / "home"
  home.mkdir()
  for var, val in (("HOME", str(home)),
                   ("XDG_CONFIG_HOME", str(home / ".config")),
                   ("GIT_CONFIG_GLOBAL", "/dev/null"),
                   ("GIT_CONFIG_SYSTEM", "/dev/null")):
    monkeypatch.setenv(var, val)

  ws = fork_workspace.create(str(repo), _root(tmp_path), "id1")

  assert Path(ws.path, "a.txt").read_text() == "uncommitted edit\n"
  ws.cleanup()


def test_the_snapshot_stash_is_created_with_an_explicit_identity(
    tmp_path, monkeypatch):
  """Permanent guard for the case the machine cannot reproduce on demand:
  some git builds auto-detect a committer, others exit non-zero, and the
  silent fallback then hands the fork HEAD instead of the user's edits. Pin
  the identity on the command line (fails without the `-c user.*` pair even
  where auto-detection happens to work)."""
  repo = _repo(tmp_path)
  (repo / "a.txt").write_text("uncommitted edit\n", encoding="utf-8")
  seen: list[list[str]] = []
  real_run = fork_workspace._run

  def spy(cmd, *args, **kwargs):
    if "stash" in cmd:
      seen.append(list(cmd))
    return real_run(cmd, *args, **kwargs)

  monkeypatch.setattr(fork_workspace, "_run", spy)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "id0")
  ws.cleanup()

  assert seen, "create() must capture the working tree with `stash create`"
  assert "user.name=nemo" in seen[0]
  assert "user.email=nemo@localhost" in seen[0]


def test_snapshot_size_counts_what_the_snapshot_holds_not_ignored_trees(
    tmp_path):
  """An ignored `node_modules` is never part of a worktree snapshot, so it
  must not push an otherwise small repository over MAX_SNAPSHOT_FILES."""
  repo = _repo(tmp_path)
  (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
  modules = repo / "node_modules"
  modules.mkdir()
  for i in range(5):
    (modules / f"{i}.js").write_text("x\n", encoding="utf-8")

  files, _size = fork_workspace._snapshot_size(str(repo))
  assert files == 2, "only a.txt and .gitignore are snapshot content"
  # Control: the old directory walk counts the ignored tree.
  assert fork_workspace._walk_size(str(repo))[0] == 7


def test_an_unreclaimable_leftover_cannot_break_daemon_start(tmp_path,
                                                             monkeypatch):
  """sweep runs from ForkManager.__init__. A git that times out on one
  leftover must log and move on — an escaping exception would kill the bot
  before it answered a single message."""
  import json
  root = Path(_root(tmp_path))
  root.mkdir(parents=True)
  left = root / "left"
  left.mkdir()
  (root / "left.json").write_text(json.dumps({
    "project": str(tmp_path / "gone"),
    "branch": "nemo/fork-x",
    "worktree": str(left),
  }), encoding="utf-8")
  real_run = fork_workspace._run

  def hang_on_commit(cmd, *args, **kwargs):
    if "commit" in cmd:
      raise subprocess.TimeoutExpired(cmd, 1)
    return real_run(cmd, *args, **kwargs)

  monkeypatch.setattr(fork_workspace, "_run", hang_on_commit)
  monkeypatch.setattr(fork_workspace, "_swept_roots", set())

  fork_workspace.sweep(str(root))  # must not raise


def test_cleanup_reclaims_the_whole_worktree_for_a_subdirectory_project(tmp_path):
  """`path` is `<worktree>/sub` when the project is a subdirectory; removing
  that path is rejected by git ("not a working tree") and used to leave the
  worktree behind while reporting a clean release."""
  repo = _repo(tmp_path)
  sub = repo / "sub"
  sub.mkdir()
  (sub / "b.txt").write_text("sub\n", encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", "sub")

  ws = fork_workspace.create(str(sub), _root(tmp_path), "sd1")
  assert os.path.realpath(ws.path) != os.path.realpath(ws.worktree_top)
  (sub / "b.txt").write_text("changed\n", encoding="utf-8")
  (Path(ws.path) / "b.txt").write_text("changed by fork\n", encoding="utf-8")

  assert ws.commit("fork work") is True
  assert ws.cleanup() == "", "nothing kept — the release must be clean"

  assert not os.path.exists(ws.worktree_top), "worktree dir must be gone"
  listing = _git(repo, "worktree", "list", "--porcelain")
  assert os.path.realpath(ws.worktree_top) not in [
    os.path.realpath(line.split(" ", 1)[1])
    for line in listing.splitlines() if line.startswith("worktree ")]
  assert _git(repo, "show", "nemo/fork-sd1:sub/b.txt") == "changed by fork\n"


def test_a_failing_pre_commit_hook_cannot_break_the_fork(tmp_path):
  """The daemon's snapshot/close commits are bookkeeping, not the user's
  commits: a repo hook that rejects them must not leave the fork unable to
  save or release its work (`--no-verify`)."""
  repo = _repo(tmp_path)
  hook = repo / ".git" / "hooks" / "pre-commit"
  hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
  hook.chmod(0o755)
  head = _git(repo, "rev-parse", "HEAD").strip()

  ws = fork_workspace.create(str(repo), _root(tmp_path), "h1")
  # The baseline commit landed despite the hook (head moved on the branch).
  assert ws.base != head, "baseline commit was rejected by the repo hook"

  Path(ws.path, "c.txt").write_text("work\n", encoding="utf-8")
  assert ws.commit("fork work") is True
  assert ws.cleanup() == ""
  assert _git(repo, "show", "nemo/fork-h1:c.txt") == "work\n"


def test_control_removing_the_subdirectory_path_leaves_the_worktree_behind(
  tmp_path,
):
  """Permanent control for the cleanup fix: `git worktree remove <path>`
  (the OLD target when the project is a subdirectory) is rejected by git, so
  the worktree and its registration survive — exactly what the fix avoids."""
  repo = _repo(tmp_path)
  sub = repo / "sub"
  sub.mkdir()
  (sub / "b.txt").write_text("sub\n", encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", "sub")
  ws = fork_workspace.create(str(sub), _root(tmp_path), "ctl1")

  done = subprocess.run(
    ["git", "-C", ws.worktree_top, "worktree", "remove", "--force", ws.path],
    capture_output=True, text=True, env=_clean_env())

  assert done.returncode != 0, "git accepted a path that is not a worktree"
  assert os.path.exists(ws.worktree_top)


def test_control_a_pre_commit_hook_does_fire_for_a_plain_commit(tmp_path):
  """Permanent control for --no-verify: proves the hook really would reject
  a commit made without it, so the passing test above is meaningful."""
  repo = _repo(tmp_path)
  hook = repo / ".git" / "hooks" / "pre-commit"
  hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
  hook.chmod(0o755)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "ctl2")
  Path(ws.path, "c.txt").write_text("work\n", encoding="utf-8")
  subprocess.run(["git", "-C", ws.worktree_top, "add", "-A"], check=True,
                 env=_clean_env())

  done = subprocess.run(
    ["git", "-C", ws.worktree_top, "-c", "user.name=t", "-c",
     "user.email=t@t", "commit", "-m", "plain"],
    capture_output=True, text=True, env=_clean_env())

  assert done.returncode != 0, "the pre-commit hook did not fire"


def test_a_fork_guard_fails_closed_and_refuses_unsandboxed_bash(tmp_path):
  """The guard is the last gate before a tool runs, so its default must be
  DENY. Bash is normally pre-approved (the OS sandbox confines it), but a
  call that asks to DISABLE that sandbox would escape the workspace."""
  import asyncio
  workspace = str(tmp_path / "ws")
  project = str(tmp_path / "proj")
  os.makedirs(workspace)
  os.makedirs(project)
  guard = _build_fork_write_guard(workspace, project)

  unsandboxed = asyncio.run(
    guard("Bash", {"command": "rm -rf .", "dangerouslyDisableSandbox": True},
          None))
  assert isinstance(unsandboxed, PermissionResultDeny)
  # Plain Bash (pre-approved, sandboxed) passes; an unknown tool does not.
  assert isinstance(asyncio.run(guard("Bash", {"command": "ls"}, None)),
                    PermissionResultAllow)
  unknown = asyncio.run(guard("MultiEdit", {"file_path": f"{workspace}/a"},
                              None))
  assert isinstance(unknown, PermissionResultDeny)


def test_a_fork_sandbox_network_question_is_allowed(tmp_path):
  """The sandbox asks the guard before a sandboxed command reaches a host the
  fork's (empty) allowlist does not cover. Denying that ask left every fork
  with no network at all: the command saw `CONNECT tunnel failed, response
  403` and the model reported "this branch has no network" (2026-12-10,
  oc_9d7ad8e2…). Egress is not what this guard confines — it guards writes,
  and Bash reaches the filesystem only through the OS sandbox either way."""
  import asyncio
  workspace = str(tmp_path / "ws")
  project = str(tmp_path / "proj")
  os.makedirs(workspace)
  os.makedirs(project)
  guard = _build_fork_write_guard(workspace, project)

  allowed = asyncio.run(
    guard("SandboxNetworkAccess", {"host": "api.github.com"}, None))
  assert isinstance(allowed, PermissionResultAllow)


def test_control_without_the_network_case_a_fork_is_offline(tmp_path):
  """Pins the fix: with the new branch patched out, the SAME permission
  request falls through to the fail-closed default and is DENIED — which the
  sandbox turns into the 403 the user saw. A fork that is merely read-only
  still loads no settings, so this is the only thing standing between it and
  the network."""
  import asyncio
  from unittest import mock

  from nemo import claude_agent as ca

  workspace = str(tmp_path / "ws")
  project = str(tmp_path / "proj")
  os.makedirs(workspace)
  os.makedirs(project)
  guard = _build_fork_write_guard(workspace, project)

  with mock.patch.object(ca, "_SANDBOX_NETWORK_TOOL", "<not-the-ask>"):
    denied = asyncio.run(
      guard("SandboxNetworkAccess", {"host": "api.github.com"}, None))
  assert isinstance(denied, PermissionResultDeny)


def test_a_fork_wires_the_monitor_and_websearch_denials(tmp_path):
  """A fork has no daemon watch armer and no client-side search: `Monitor`
  would be spawned by the CLI as its own child (the architecture
  nemo/watches.py replaced) and `WebSearch` returns FABRICATED results on a
  non-Anthropic gateway. Both must be hooked, and Monitor must deny."""
  import asyncio
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  ws_path = str(tmp_path / "forks" / "h9")
  os.makedirs(ws_path)
  opts = _fork_options(
    tmp_path, ForkWorkspaceSpec(path=ws_path, branch="nemo/fork-h9"))
  matchers = {m.matcher for m in opts.hooks["PreToolUse"]}
  assert {"Monitor", "WebSearch"} <= matchers

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._endpoint = EndpointConfig()
  denied = asyncio.run(
    agent._on_fork_tool_use({"tool_name": "Monitor"}, None, None))
  assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_read_only_fork_denies_every_file_mutator():
  """The composed deny list is the one Python actually binds — a second
  literal of the same name used to shadow it (and swallow a comment)."""
  from nemo.claude_agent import _FORK_DISALLOWED_TOOLS
  assert {"Write", "Edit", "NotebookEdit", "Agent", "Skill"} <= set(
    _FORK_DISALLOWED_TOOLS)


def test_cleanup_keeps_the_worktree_when_the_dirty_check_cannot_run(tmp_path,
                                                                    monkeypatch):
  """A dirty-check that FAILED must read as dirty, never as clean: the commit
  had just failed for the same reason (a hung git), and force-removing would
  destroy the only copy of the work."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "dc1")
  Path(ws.path, "unsaved.txt").write_text("do not lose me\n", encoding="utf-8")
  real_run = fork_workspace._run

  def status_times_out(cmd, *args, **kwargs):
    if "status" in cmd:
      raise subprocess.TimeoutExpired(cmd, 1)
    return real_run(cmd, *args, **kwargs)

  monkeypatch.setattr(fork_workspace, "_run", status_times_out)

  assert ws.cleanup() == ws.path, "an unknown dirty state must keep the worktree"
  assert Path(ws.path, "unsaved.txt").exists()
  # Control: the old `_git_out` check reports "" (clean) for the same
  # failure — that empty string is what used to justify the deletion.
  assert fork_workspace._git_out(ws.path, "status", "--porcelain") == ""


def test_a_timed_out_merge_is_aborted_and_reported(tmp_path, monkeypatch):
  """`_run` raises on a timeout; without a guard the abort never ran while
  the card claimed "nothing was changed"."""
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "mt1")
  Path(ws.path, "a.txt").write_text("fork version\n", encoding="utf-8")
  ws.commit("fork work")
  ws.cleanup()
  real_run = fork_workspace._run
  aborted: list[list[str]] = []

  def merge_times_out(cmd, *args, **kwargs):
    if "merge" in cmd and "--abort" in cmd:
      aborted.append(list(cmd))
      return real_run(cmd, *args, **kwargs)
    if "merge" in cmd:
      raise subprocess.TimeoutExpired(cmd, 1)
    return real_run(cmd, *args, **kwargs)

  monkeypatch.setattr(fork_workspace, "_run", merge_times_out)
  home = fork_workspace.head_target(str(repo))
  try:
    fork_workspace.merge_branch(str(repo), ws.branch, home)
  except fork_workspace.ForkWorkspaceError as e:
    assert "did not finish" in str(e)
  else:
    raise AssertionError("a timed-out merge must not be reported as success")
  assert aborted, "the merge must be aborted before the failure is reported"


def test_sweep_leaves_a_workspace_whose_daemon_is_still_alive(tmp_path,
                                                              monkeypatch):
  """Two daemons for one chat do happen; the second must not commit and
  delete the first one's live fork. A pid-recorded workspace whose owner is
  alive is skipped (pid 1 is always alive and is never ours)."""
  import json
  repo = _repo(tmp_path)
  root = Path(_root(tmp_path))
  root.mkdir(parents=True)
  left = root / "live"
  left.mkdir()
  (left / "x.txt").write_text("in progress\n", encoding="utf-8")
  (root / "live.json").write_text(json.dumps({
    "project": str(repo), "branch": "nemo/fork-live",
    "worktree": str(left), "pid": 1,
  }), encoding="utf-8")
  monkeypatch.setattr(fork_workspace, "_swept_roots", set())

  fork_workspace.sweep(str(root))

  assert left.exists(), "a live daemon's workspace must not be reclaimed"


def test_a_relative_write_target_is_resolved_inside_the_workspace(tmp_path):
  """A relative Write path is relative to the FORK's cwd, so resolving it
  against the daemon's cwd used to deny legitimate in-workspace edits."""
  import asyncio
  workspace = str(tmp_path / "ws")
  project = str(tmp_path / "proj")
  os.makedirs(workspace)
  os.makedirs(project)
  guard = _build_fork_write_guard(workspace, project)

  allowed = asyncio.run(
    guard("Write", {"file_path": "src/app.py", "content": "x"}, None))
  assert type(allowed).__name__ == "PermissionResultAllow"

  escaping = asyncio.run(
    guard("Write", {"file_path": "../proj/app.py", "content": "x"}, None))
  assert type(escaping).__name__ == "PermissionResultDeny"


def test_a_leaked_git_index_variable_cannot_redirect_the_fork_s_git(
    tmp_path, monkeypatch):
  """`git commit` exports GIT_INDEX_FILE (and GIT_DIR & co) to its hooks, so
  a pre-commit hook running the test suite made every nested `git -C <tmp>`
  operate on the OUTER repo's index ("fatal: .git/index: index file open
  failed: Not a directory"). 15 fork tests failed and the commit was
  blocked. The fork's own git calls must not inherit the caller's repo."""
  repo = _repo(tmp_path)
  monkeypatch.chdir(repo)
  monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
  monkeypatch.setenv("GIT_DIR", ".git")

  ws = fork_workspace.create(str(repo), _root(tmp_path), "leaky")

  assert ws.branch == "nemo/fork-leaky"
  assert Path(ws.path, "a.txt").read_text() == "one\n"


def test_control_a_leaked_git_index_breaks_a_nested_git_command(
    tmp_path, monkeypatch):
  """The permanent control for the test above: with the sanitization
  patched out, the very same setup reproduces the hook's failure — so the
  passing test is the fix, not a git quirk that stopped happening."""
  import pytest
  repo = _repo(tmp_path)
  monkeypatch.chdir(repo)
  monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
  monkeypatch.setenv("GIT_DIR", ".git")
  monkeypatch.setattr(fork_workspace, "_git_env", lambda: None)

  with pytest.raises(fork_workspace.ForkWorkspaceError):
    fork_workspace.create(str(repo), _root(tmp_path), "leaky")


def _absolute_git_dir(ws) -> Path:
  return Path(_git(ws.worktree_top, "rev-parse", "--absolute-git-dir").strip())


def test_a_real_commit_failure_raises_instead_of_reading_as_nothing(tmp_path):
  """A `git commit` that FAILS must not return False.

  `commit()` returning False means "there was nothing to commit" — the close
  path then treats the fork as empty, releases the checkout and pops the
  session. A real commit failure leaves the branch equal to its base, so
  `changed_files()` is empty and the same False made a failed fork look
  empty: the retry path was unreachable. A held index.lock is a plain,
  non-raising git failure, so it pins the distinction.
  """
  import pytest
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "f15")
  Path(ws.path, "c.txt").write_text("hello\n", encoding="utf-8")
  lock = _absolute_git_dir(ws) / "index.lock"
  lock.write_text("", encoding="utf-8")
  try:
    with pytest.raises(fork_workspace.ForkWorkspaceError):
      ws.commit("fork work")
  finally:
    lock.unlink()
  # Control: the SAME workspace with nothing to commit returns False, so the
  # two outcomes above are genuinely distinguished.
  assert ws.commit("fork work") is True
  assert ws.changed_files() == ["c.txt"]
  ws.cleanup()


def test_cleanup_of_a_vanished_worktree_releases_the_branch(tmp_path):
  """A worktree dir removed outside the daemon must not be reported "kept".

  `cleanup()` used to run `git status` in a missing directory, get an
  OSError, and treat that as "still dirty" — so the decision's Discard
  reported a false reason and never reached the branch delete. A directory
  that is gone holds no work to protect.
  """
  import shutil
  repo = _repo(tmp_path)
  ws = fork_workspace.create(str(repo), _root(tmp_path), "f16")
  branch = ws.branch
  gone = ws.worktree_top
  shutil.rmtree(gone)
  # Control: the pre-fix dirty check ran `git status` in the missing dir and
  # got a FAILURE — which the old code read as "still dirty, keep it", so it
  # never reached the branch delete and reported a false reason.
  assert fork_workspace._run(
    ["git", "-C", ws.path, "status", "--porcelain"]).returncode != 0
  assert ws.cleanup() == ""
  assert ws.branch == "", "the untouched branch is dropped, not left behind"
  assert _git(repo, "rev-parse", "--verify", branch, check=False).strip() == ""
