"""Isolated writable workspace for a ``/fork`` branch.

A fork runs concurrently with the main conversation, so it must never write
to the live project directory: both would race on the same files and the
user's working tree would change under them mid-turn. Instead each fork gets
its own snapshot:

* **worktree** — the project lives in a git repo (possibly itself a linked
  worktree). A linked worktree is created off a snapshot of the *current*
  working tree — committed state plus staged/unstaged edits, captured with
  ``git stash create`` which does NOT touch the real index or working tree —
  on a new branch ``nemo/fork-<id>``. Cheap (seconds) and the result is an
  ordinary branch the user can diff and merge with tools they already use.
  Untracked files are copied in because ``stash create`` ignores them.

A project that is not a git repo (or has no commit yet) gets **no** writable
branch: ``create`` raises and the caller REFUSES the command, pointing at
`/consult`. There is deliberately no plain-copy backend — duplicating an
arbitrary directory (a home dir, a dataset) is expensive, unbounded, and has
no branch to review or merge the work back from.

The project directory is never the fork's cwd and is never an added
directory, so a branch's own commands and its ``--isolated`` sandbox are
confined to the snapshot. The default branch inherits the main session's
settings instead (``ForkWorkspaceSpec.full_access``), where the project is
read-only by instruction only.

The **daemon** checkpoints the snapshot when preparing a merge (see
``ForkWorkspace.commit``) — an isolated fork's own ``git`` may be blocked by
its OS sandbox, the daemon is not, and the branch is the same either way.
The worktree stays available after merging so the fork can do more work.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from .coding_agent import ForkWorkspaceSpec

log = logging.getLogger(__name__)

# A single ``git``/``cp`` call must never wedge the daemon loop.
_GIT_TIMEOUT = 60

# A snapshot is created by walking the whole project, so a directory that is
# really "everything I own" (a home dir) is refused up front instead of
# copying it. A large monorepo still fits comfortably.
MAX_SNAPSHOT_FILES = 200_000
MAX_SNAPSHOT_BYTES = 20 * 1024 ** 3
# Every branch this module creates. merge/drop validate against it because
# their input arrives from a card action token, and a token can be crafted by
# anyone able to post an interactive card: without the prefix check a click
# could merge or delete an unrelated branch in any repo the daemon can reach.
FORK_BRANCH_PREFIX = "nemo/fork-"  # 20 GiB

# ``sweep`` runs once per daemon process; a re-entered main loop must not
# reap worktrees that belong to forks still alive in this process.
_swept_roots: set[str] = set()


class ForkWorkspaceError(RuntimeError):
  """The fork's isolated workspace could not be created."""


@dataclass
class ForkWorkspace:
  """One fork's writable, project-isolated directory."""

  path: str                     # cwd the fork runs in (writable)
  project: str                  # the read-only project dir the fork branched from
  branch: str = ""              # git branch holding the changes
  worktree_top: str = ""        # git worktree root (may be above `path`)
  base: str = ""                # commit the snapshot started from
  add_dirs: tuple[str, ...] = ()  # extra writable dirs (git metadata)
  meta_path: str = ""           # <root>/<id>.json, read by sweep()

  def spec(self) -> ForkWorkspaceSpec:
    """The agent-facing subset (see ``CodingAgent.fork``)."""
    return ForkWorkspaceSpec(
      path=self.path, branch=self.branch, add_dirs=self.add_dirs)

  # -- change reporting -----------------------------------------------------

  def worktree_exists(self) -> bool:
    """True if the isolated checkout is still on disk.

    It can vanish while the session still lives: the main chat (or a person)
    may `git worktree remove` + `git branch -D` a fork it believed stale
    (2026-12-22, oc_1869659d…: the hsbot main chat cleaned up this fork's
    worktree and branch on 12-20, and the fork's own `/fork close` two days
    later failed on `git add` forever). A missing checkout is NOT a commit
    failure: there is no work left to save, so `close` must end the fork
    instead of keeping it retryable forever.
    """
    return os.path.isdir(self.worktree_top or self.path)

  def changed_files(self) -> list[str]:
    """Repo-relative changed paths between the snapshot and the branch.

    Asked through the PROJECT, not the worktree: both endpoints are refs, and
    the worktree may already be gone (removed outside Nemo) while the branch
    still holds the fork's commits. `git diff --name-only` prints repo-relative
    paths from a subdirectory too.
    """
    out = _git_out(self.project, "diff", "--name-only", self.base, self.branch)
    return [line for line in out.splitlines() if line.strip()]

  def has_commits(self) -> bool:
    """Whether the fork's tip differs from its snapshot, even with no diff."""
    tip = _git_out(self.project, "rev-parse", "--verify",
                   f"refs/heads/{self.branch}").strip()
    if not tip:
      raise ForkWorkspaceError(f"could not read fork branch {self.branch}")
    return tip != self.base

  def commit(self, message: str, *, finish_merge: bool = False) -> bool:
    """Stage and commit everything in the workspace. Daemon-side on purpose:
    the fork's sandbox may block writes to the repo's git dir.

    Returns True if a commit was created and False if there was nothing to
    commit or the worktree is gone. Git failures raise ``ForkWorkspaceError``.
    Only a reviewed merge may finalize an in-progress merge commit.
    """
    if not self.worktree_exists():
      log.warning(
        "fork workspace: %s is gone — nothing to commit",
        self.worktree_top or self.path)
      return False
    merging = bool(self.merge_head())
    if merging and not finish_merge:
      raise ForkWorkspaceError("the fork has a merge in progress")
    if merging:
      self._check_conflict_markers()
      self._check_conflict_markers("--cached")
    self._stage_all()
    # -c user.* : a daemon host may have no global git identity configured.
    commit = _run([
      "git", "-C", self.worktree_top,
      "-c", "user.name=nemo", "-c", "user.email=nemo@localhost",
      "commit", "--no-verify", "-m", message,
    ])
    if commit.returncode == 0:
      return True
    out = (commit.stdout or "") + (commit.stderr or "")
    # "nothing to commit" is the normal no-change case, not a failure.
    if "nothing to commit" in out:
      return False
    detail = (commit.stderr or commit.stdout).strip()[:400]
    raise ForkWorkspaceError(f"git commit failed: {detail or 'unknown error'}")

  def _stage_all(self) -> None:
    """`git add -A`, but a failure here is the commit's failure too.

    `_git_ok` ignores the exit code by design elsewhere (best-effort housekeeping);
    here a failed `add` followed by a "nothing to commit" answer would look
    exactly like an empty fork, so it must raise.
    """
    staged = _run(["git", "-C", self.worktree_top, "add", "-A"])
    if staged.returncode != 0:
      detail = (staged.stderr or staged.stdout).strip()[:400]
      raise ForkWorkspaceError(f"git add failed: {detail or 'unknown error'}")

  def merge_head(self) -> str:
    return _git_out(self.worktree_top, "rev-parse", "--verify", "--quiet", "MERGE_HEAD").strip()

  def _check_conflict_markers(self, *args: str) -> None:
    # --check also reports whitespace warnings. Only leftover conflict
    # markers block merge finalization here.
    check = _run(["git", "-C", self.worktree_top, "diff", "--check", *args])
    if check.returncode not in (0, 2) or any(
        "leftover conflict marker" in line for line in check.stdout.splitlines()):
      raise ForkWorkspaceError("could not verify that all conflict markers were resolved")

  def pending_work(self) -> tuple[bool, bool]:
    """Uncommitted work and unpublished commits, excluding the initial snapshot."""
    dirty = False
    if self.worktree_exists():
      self._verify_checkout()
      dirty = bool(_checked_git(self.worktree_top, "status", "--porcelain", "--untracked-files=normal")
                   or self.merge_head())
    tip = _git_out(self.project, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}").strip()
    if not tip and self.worktree_exists():
      raise ForkWorkspaceError("could not read the fork branch")
    unpublished = bool(tip and tip != self.base and not _is_ancestor(
      self.project, tip, "refs/heads/main"))
    return dirty, unpublished

  def prepare_merge(self, message: str) -> tuple[str, str] | None:
    """Checkpoint the fork and put the target's merge in its worktree for review."""
    self._verify_checkout()
    if not any(self.pending_work()):
      return None
    if head_target(self.project) != "main":
      raise ForkWorkspaceError("the project must be checked out on `main`")
    target_tip = _checked_git(self.project, "rev-parse", "--verify", "refs/heads/main")
    merge_head = self.merge_head()
    if merge_head:
      if not _is_ancestor(self.project, merge_head, target_tip):
        raise ForkWorkspaceError("the fork has an in-progress merge from outside the history of `main`")
    else:
      self.commit(message)
      if not _is_ancestor(self.worktree_top, target_tip):
        result = _run([
          "git", "-C", self.worktree_top, "-c", f"core.hooksPath={os.devnull}",
          "merge", "--no-ff", "--no-commit", "--no-verify", "--no-autostash", target_tip,
        ])
        if result.returncode and self.merge_head() != target_tip:
          raise ForkWorkspaceError((result.stderr or result.stdout).strip())
    conflicts = _checked_git(self.worktree_top, "diff", "--name-only", "--diff-filter=U")
    return target_tip, conflicts

  def finish_merge(self, target_tip: str, message: str) -> None:
    self._verify_checkout()
    self.commit(message, finish_merge=True)
    merge_branch(self.project, self.branch, "main", expected_tip=target_tip)

  def remove(self, *, discard: bool = False) -> None:
    """Remove only this registered fork, forcing removal after explicit discard."""
    if not self.branch.startswith(FORK_BRANCH_PREFIX):
      raise ForkWorkspaceError("the workspace does not own a fork branch")
    if not discard and any(self.pending_work()):
      raise ForkWorkspaceError("the fork has unmerged work")
    registered = self.worktree_exists()
    if registered:
      self._verify_checkout()
    elif branch_exists(self.project, self.branch):
      records = _checked_git(self.project, "worktree", "list", "--porcelain", "-z").split("\0\0")
      path = f"worktree {os.path.realpath(self.worktree_top)}"
      branch = f"branch refs/heads/{self.branch}"
      registered = any(record.startswith(path + "\0") and branch in record.split("\0")
                       for record in records)
    if registered:
      args = ["worktree", "remove"]
      if discard:
        args.append("--force")
      _checked_git(self.project, *args, self.worktree_top)
    if branch_exists(self.project, self.branch):
      drop_branch(self.project, self.branch)
    _remove_quietly(self.meta_path)

  def _verify_checkout(self) -> None:
    if head_target(self.worktree_top) != self.branch or not self.branch.startswith(FORK_BRANCH_PREFIX):
      raise ForkWorkspaceError("the fork worktree is no longer checked out on its own branch")

  def cleanup(self) -> str:
    """Release the workspace. Returns a non-empty path if it was kept.

    The worktree directory is removed but its branch is kept (that branch IS
    the fork's output). If the worktree still holds uncommitted changes (the
    commit failed), it is KEPT: deleting it would silently discard work.
    """
    # A dirty-check that FAILED must be treated as dirty. `_git_out` returns
    # "" for a non-zero exit, an OSError and a timeout alike, so using it here
    # read a failed/timeout `git status` as "clean" and force-removed a
    # worktree whose uncommitted work the commit had just failed to save.
    # A worktree directory that is GONE is the one exception: there is no
    # work left in it to protect, and treating it as "kept" reported a false
    # reason and blocked the decision's branch operation.
    if os.path.isdir(self.path):
      try:
        status = _run(["git", "-C", self.path, "status", "--porcelain"])
      except (OSError, subprocess.TimeoutExpired) as e:
        log.warning(
          "fork workspace: cannot check %s for uncommitted changes (%s) — "
          "keeping it", self.path, e)
        return self.path
      if status.returncode != 0:
        log.warning(
          "fork workspace: git status failed for %s (%s) — keeping it",
          self.path, (status.stderr or status.stdout).strip()[:300])
        return self.path
      if status.stdout.strip():
        log.warning(
          "fork workspace: %s still has uncommitted changes — keeping it",
          self.path)
        return self.path
    else:
      log.info("fork workspace: %s is already gone; releasing its branch",
               self.path)
    # Address the repo through the PROJECT: by now the worktree (and with it
    # `worktree_top`) may be gone, and a branch operation is fine from the
    # project — a subdirectory of it included. `rev-parse` on a missing
    # worktree returned "" for BRANCH, which made a vanished worktree's
    # branch look non-empty and left it behind.
    changed = _git_out(self.project, "rev-parse", self.branch).strip()
    base = _git_out(self.project, "rev-parse", self.base).strip()
    # The worktree is registered at its TOP, which differs from `self.path`
    # when the project is a subdirectory of the repo (`path` is then
    # `<worktree>/sub`). Removing `path` is rejected by git ("not a working
    # tree") and the rmtree fallback would only delete the subdir, leaving
    # the worktree — and its registration — behind.
    try:
      removed = _run(["git", "-C", self.worktree_top, "worktree", "remove",
                      "--force", self.worktree_top or self.path])
    except (OSError, subprocess.TimeoutExpired) as e:
      # Keeping the directory is the safe outcome; raising out of cleanup()
      # would escape the fire-and-forget close task and leave no card at all.
      log.warning("fork workspace: worktree remove could not run: %s", e)
      return self.worktree_top or self.path
    if removed.returncode != 0:
      # Best effort: a stale/locked worktree still must not leak a directory.
      shutil.rmtree(self.worktree_top or self.path, ignore_errors=True)
      # Prune from the PROJECT: the worktree is gone, so `-C <worktree>`
      # cannot run — and without the prune the branch stays "checked out"
      # and `git branch -D` refuses it.
      _git_ok(self.project, "worktree", "prune")
    if changed and base and changed == base:
      # Nothing was written — drop the empty branch instead of littering.
      # The worktree dir is gone by now, so address the repo through the
      # project (a subdirectory of it is fine for a branch operation).
      _git_ok(self.project, "branch", "-D", self.branch)
      self.branch = ""
    _remove_quietly(self.meta_path)
    return ""


DETACHED_TARGET_PREFIX = "@detached:"


def head_target(project: str) -> str:
  """What a merge would land in RIGHT NOW — the value a close card promises.

  A branch name, or ``@detached:<commit>`` for a detached HEAD (":" is not
  legal in a git ref name, so the prefix can never collide with a branch),
  or "" when git cannot answer. Both forms are verifiable at click time.
  """
  top = _git_out(project, "rev-parse", "--show-toplevel").strip()
  if not top:
    return ""
  name = _git_out(top, "rev-parse", "--abbrev-ref", "HEAD").strip()
  if name and name != "HEAD":
    return name
  commit = _git_out(top, "rev-parse", "HEAD").strip()
  return f"{DETACHED_TARGET_PREFIX}{commit}" if commit else ""


def branch_exists(project: str, branch: str) -> bool:
  """True if `branch` is still a branch of the project's repo.

  Only a ``FORK_BRANCH_PREFIX`` branch can be a fork's branch; anything else
  is refused rather than probed (the registry is read from disk and its rows
  are validated by this before anything is shown or merged).
  """
  if not branch or not branch.startswith(FORK_BRANCH_PREFIX):
    return False
  return bool(_git_out(
    project, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").strip())


def list_fork_branches(project: str) -> list[str]:
  """Every fork branch that still exists in the project's repo, sorted.

  Lets `/forks` adopt a branch that predates the persisted-branch registry (or
  whose record was lost) straight from git instead of hiding its work.
  """
  top = _git_out(project, "rev-parse", "--show-toplevel").strip()
  if not top:
    return []
  out = _git_out(top, "for-each-ref", "--format=%(refname:short)",
                 f"refs/heads/{FORK_BRANCH_PREFIX}*")
  return sorted(
    line.strip() for line in out.splitlines()
    if line.strip().startswith(FORK_BRANCH_PREFIX))


def branch_merged(project: str, branch: str) -> bool:
  """True if `branch` is already merged into the project's current HEAD.

  Used by the `/forks` listing to drop a branch the user landed by hand: the
  decision is complete, even though `git merge` leaves the branch ref behind.
  """
  top = _git_out(project, "rev-parse", "--show-toplevel").strip()
  if not top or not branch_exists(project, branch):
    return False
  return _is_ancestor(top, branch)


def merge_branch(project: str, branch: str, expected_target: str, *, expected_tip: str = "") -> str:
  """Sync the fork with the target, then land the result in the project.

  Prepare the sync from the fork tip in a detached worktree. A sync conflict
  stays out of the project checkout, and a blocked landing leaves the fork's
  ref and worktree intact for a retry. Returns the destination on success.

  ``expected_target`` is the destination the close card NAMED (see
  ``head_target``), and it is REQUIRED: the click can arrive long after that
  card was written (possibly after a daemon restart), and the checkout may
  have moved meanwhile. Merging into a checkout the user did not pick is
  silent, destructive surprise, so a moved target is a refusal. There is no
  unverified path: an empty target (nothing could be read when the card was
  made) is a refusal too, and a detached checkout is verified against the
  COMMIT it was on, not just "some HEAD".
  """
  feature = branch or ""
  top = _git_out(project, "rev-parse", "--show-toplevel").strip()
  if not top:
    raise ForkWorkspaceError(f"{project} is not a git repository")
  if not feature:
    raise ForkWorkspaceError("no branch to merge")
  if not feature.startswith(FORK_BRANCH_PREFIX):
    raise ForkWorkspaceError(
      f"{feature} is not a fork branch; refusing to merge it")
  feature_ref = f"refs/heads/{feature}"
  tip = _git_out(top, "rev-parse", "--verify", feature_ref).strip()
  if not tip:
    raise ForkWorkspaceError(f"branch {feature} no longer exists")
  if not expected_target:
    raise ForkWorkspaceError(
      "this card does not name where it merges into (the project's checkout "
      "could not be read when the fork closed), so nothing was merged. "
      f"Merge by hand with `git merge --no-ff {feature}`.")
  current_target = head_target(top)
  if expected_target.startswith(DETACHED_TARGET_PREFIX):
    promised = expected_target[len(DETACHED_TARGET_PREFIX):]
    if current_target != expected_target:
      raise ForkWorkspaceError(
        "this card merges into the detached checkout at "
        f"{promised[:12]}, but that checkout has moved since — nothing was "
        "merged. Check out that commit and click again, or merge by hand.")
    target = f"detached HEAD ({promised[:12]})"
  else:
    target = current_target or "HEAD"
    if target != expected_target:
      raise ForkWorkspaceError(
        f"this card merges into `{expected_target}`, but the project is on "
        f"`{target}` now — nothing was merged. Check out `{expected_target}` "
        "and click again, or merge by hand.")
  # A retried click after the branch was already merged (here, or by hand) has
  # nothing to write.
  target_tip = _git_out(top, "rev-parse", "--verify", "HEAD").strip()
  if not target_tip:
    raise ForkWorkspaceError("could not read the merge target's HEAD")
  if expected_tip and target_tip != expected_tip:
    raise ForkWorkspaceError("`main` moved during preparation. Run `/fork merge` again")
  if _is_ancestor(top, tip, target_tip):
    return target
  if expected_tip and not _is_ancestor(top, target_tip, tip):
    raise ForkWorkspaceError("The fork no longer contains the reviewed `main` commit. Run `/fork merge` again")
  retry = "Run `/fork merge` again." if expected_tip else "Click Merge again."
  with _sync_fork(top, tip, target_tip, feature, target) as prepared:
    if (head_target(top) != expected_target
        or _git_out(top, "rev-parse", "--verify", "HEAD").strip() != target_tip):
      raise ForkWorkspaceError(
        f"the target `{target}` moved during preparation. {retry}")
    if _git_out(top, "rev-parse", "--verify", feature_ref).strip() != tip:
      raise ForkWorkspaceError(
        f"the fork branch `{feature}` moved during preparation. {retry}")
    _merge_into_checkout(top, prepared, f"Merge {feature}")
  return target


@contextmanager
def _sync_fork(top: str, tip: str, target_tip: str, feature: str,
               target: str) -> Iterator[str]:
  if _is_ancestor(top, target_tip, tip):
    yield tip
    return
  # Keep the detached HEAD around until landing pins the merge commit in the
  # target's history. Neither step needs to move the original fork branch.
  with tempfile.TemporaryDirectory(
      prefix="nemo-fork-merge-", ignore_cleanup_errors=True) as root:
    scratch = os.path.join(root, "worktree")
    try:
      try:
        added = _run(["git", "-C", top, "-c", f"core.hooksPath={os.devnull}",
                      "worktree", "add", "--detach", scratch, tip])
        if added.returncode != 0:
          detail = (added.stderr or added.stdout).strip()[:400]
          raise ForkWorkspaceError(f"could not create merge worktree: {detail}")
        _merge_into_checkout(scratch, target_tip, f"Merge {target} into {feature}",
                             run_hooks=False)
        merged = _git_out(scratch, "rev-parse", "--verify", "HEAD").strip()
        if not merged:
          raise ForkWorkspaceError("could not read the synchronized fork commit")
      except (ForkWorkspaceError, OSError, subprocess.TimeoutExpired) as e:
        raise ForkWorkspaceError(
          f"could not sync `{target}` into `{feature}`: {e}") from e
      yield merged
    finally:
      if os.path.exists(scratch) and not _git_ok(
          top, "worktree", "remove", "--force", scratch):
        log.warning("fork merge: could not remove temporary worktree %s", scratch)


def _merge_into_checkout(top: str, source: str, message: str,
                         *, run_hooks: bool = True) -> None:
  # An existing merge belongs to the user. Never abort it on our error path.
  if _git_out(top, "rev-parse", "--verify", "--quiet", "MERGE_HEAD"):
    raise ForkWorkspaceError("finish or abort the merge already in progress")
  cmd = ["git", "-C", top, "-c", "user.name=nemo", "-c", "user.email=nemo@localhost"]
  if not run_hooks:
    cmd.extend(("-c", f"core.hooksPath={os.devnull}"))
  try:
    done = _run(cmd + [
      "merge", "--commit", "--no-ff", "--no-verify", "--no-autostash",
      "-m", message, source])
  except (OSError, subprocess.TimeoutExpired) as e:
    # A merge that never returned may have written MERGE_HEAD / conflict
    # markers before dying; leaving that behind while reporting a clean
    # abort would hand the user a half-merged checkout.
    _git_ok(top, "merge", "--abort")
    raise ForkWorkspaceError(f"git merge did not finish ({e})") from e
  if done.returncode == 0 and _is_ancestor(top, source):
    return
  # A conflicted merge leaves a dirty index and a MERGE_HEAD; undo it so a
  # failed merge never leaves the user's checkout half-merged.
  _git_ok(top, "merge", "--abort")
  if done.returncode == 0:
    raise ForkWorkspaceError("Git exited successfully without landing the merge")
  detail = (done.stderr or done.stdout).strip()
  raise ForkWorkspaceError(detail[:400] or "git merge failed")


def _is_ancestor(top: str, feature: str, head: str = "HEAD") -> bool:
  try:
    return _run(["git", "-C", top, "merge-base", "--is-ancestor",
                 feature, head]).returncode == 0
  except (OSError, subprocess.TimeoutExpired) as e:
    log.warning("fork merge: ancestor check could not run: %s", e)
    return False


def drop_branch(project: str, branch: str) -> str:
  """Delete a CLOSED fork's branch (the user chose to discard its work).

  Returns the branch name. git refuses while the branch is still checked out
  in a worktree (a fork that could not be committed cleanly is kept there) —
  that refusal is surfaced instead of being forced, because the worktree is
  the only copy of the uncommitted work.
  """
  feature = branch or ""
  top = _git_out(project, "rev-parse", "--show-toplevel").strip()
  if not top:
    raise ForkWorkspaceError(f"{project} is not a git repository")
  if not feature:
    raise ForkWorkspaceError("no branch to delete")
  if not feature.startswith(FORK_BRANCH_PREFIX):
    raise ForkWorkspaceError(
      f"{feature} is not a fork branch; refusing to delete it")
  if not _git_out(top, "rev-parse", "--verify", f"refs/heads/{feature}"):
    raise ForkWorkspaceError(f"branch {feature} no longer exists")
  done = _run(["git", "-C", top, "branch", "-D", feature])
  if done.returncode != 0:
    detail = (done.stderr or done.stdout).strip()
    raise ForkWorkspaceError(detail[:400] or "git branch -D failed")
  return feature


def create(project_dir: str, root: str, fork_id: str) -> ForkWorkspace:
  """Snapshot ``project_dir`` into a fresh writable workspace under ``root``."""
  project = os.path.abspath(project_dir)
  if not os.path.isdir(project):
    raise ForkWorkspaceError(f"project directory does not exist: {project}")
  _refuse_unsafe_snapshot(project, root)
  os.makedirs(root, exist_ok=True)
  path = os.path.join(root, fork_id)
  meta_path = os.path.join(root, f"{fork_id}.json")

  top = _git_out(project, "rev-parse", "--show-toplevel").strip()
  if not top:
    raise ForkWorkspaceError(
      f"{project} is not a git repository")
  ws = _create_worktree(project, top, path, fork_id, meta_path)
  if ws is None:
    raise ForkWorkspaceError(
      f"could not create a git worktree for {project} (no commits yet, or "
      f"git refused — see the daemon log)")
  return ws


def _is_within(child: str, parent: str) -> bool:
  """True if ``child`` is ``parent`` or below it (real paths, symlinks resolved)."""
  child, parent = os.path.realpath(child), os.path.realpath(parent)
  return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _refuse_unsafe_snapshot(project: str, root: str) -> None:
  """Reject a project/root pair that would put the snapshot inside itself, or
  a tree too large to snapshot.

  The default fork root is ``~/.nemo/forks/<chat>``, so forking from the *home
  directory* puts the destination inside the source. While the copy backend
  existed, ``cp -R`` then copied the destination into itself, recursing until
  the path was too long and littering the project with ``forks/x/forks/x/…``
  (verified on macOS, 2026-12-10) — and ``sweep`` could delete entries under a
  root that contains the project. Both directions are still refused: a
  worktree checked out inside the project is just as wrong (git would see it
  as untracked content).
  """
  if _is_within(root, project):
    raise ForkWorkspaceError(
      f"the fork workspace root ({root}) is inside the project directory "
      f"({project}); pick a directory outside it, or fork from a subdirectory")
  if _is_within(project, root):
    raise ForkWorkspaceError(
      f"the fork workspace root ({root}) contains the project directory "
      f"({project}); sweeping old workspaces could delete files in the "
      f"project — pick a fork root outside it")
  files, size = _snapshot_size(project)
  if files > MAX_SNAPSHOT_FILES or size > MAX_SNAPSHOT_BYTES:
    raise ForkWorkspaceError(
      f"the project has {files:,} files (~{size / 1024 ** 3:.1f} GB), too "
      f"large to snapshot for a writable fork; fork from a smaller directory")


def _snapshot_size(project: str) -> tuple[int, int]:
  """Count files/bytes of the tree a worktree snapshot would actually hold.

  git's own view is the right one: tracked files plus untracked
  non-ignored ones — exactly what ``stash create`` + ``_copy_untracked``
  put in the worktree. Walking the directory instead counted ignored trees
  such as ``node_modules`` (or a huge ``.venv``), so a repository git itself
  considers small was refused as "too large to snapshot".

  A non-git directory (refused a moment later by ``create``) has no
  ``ls-files`` view; it falls back to walking, which is the best available
  answer for the refusal message.
  """
  listing = _git_out(
    project, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
  if not listing:
    return _walk_size(project)
  files = size = 0
  for rel in listing.split("\0"):
    if not rel:
      continue
    try:
      st = os.lstat(os.path.join(project, rel))
    except OSError:
      continue  # deleted between listing and stat
    files += 1
    size += st.st_size
    if files > MAX_SNAPSHOT_FILES or size > MAX_SNAPSHOT_BYTES:
      return files, size
  return files, size


def _walk_size(project: str) -> tuple[int, int]:
  """Fallback for a non-git tree: count every file except ``.git``."""
  files = size = 0
  for dirpath, dirnames, filenames in os.walk(project, onerror=lambda _e: None):
    dirnames[:] = [d for d in dirnames if d != ".git"]
    for name in filenames:
      try:
        st = os.lstat(os.path.join(dirpath, name))
      except OSError:
        continue
      files += 1
      size += st.st_size
      if files > MAX_SNAPSHOT_FILES or size > MAX_SNAPSHOT_BYTES:
        return files, size
  return files, size


def _create_worktree(
  project: str, top: str, path: str, fork_id: str, meta_path: str,
) -> ForkWorkspace | None:
  # A repo with no commits yet has no base — the caller refuses the fork.
  head = _git_out(top, "rev-parse", "HEAD").strip()
  if not head:
    return None
  # Include uncommitted work: the fork must see the files as the user does
  # right now, not as of the last commit. `stash create` writes a commit
  # object without touching the index, working tree, or stash list. It needs
  # a committer identity like any commit — without one git exits non-zero on
  # a machine with no global user.name, and a silent fallback to `head` would
  # hand the fork a snapshot that is missing exactly the edits the user has
  # in front of them.
  stash = _run([
    "git", "-C", project,
    "-c", "user.name=nemo", "-c", "user.email=nemo@localhost",
    "stash", "create",
  ])
  base = stash.stdout.strip() if stash.returncode == 0 else ""
  if not base:
    if stash.returncode != 0:
      log.warning(
        "fork workspace: git stash create failed (%s); the snapshot starts "
        "at HEAD and does not include uncommitted edits",
        (stash.stderr or stash.stdout).strip()[:300])
    base = head
  branch = f"{FORK_BRANCH_PREFIX}{fork_id}"
  try:
    added = _run(["git", "-C", top, "worktree", "add", "-b", branch, path, base])
  except (OSError, subprocess.TimeoutExpired) as e:
    # A hung/blocked git must REFUSE the fork (the caller turns None into a
    # ForkWorkspaceError) instead of escaping as a bare exception out of a
    # fire-and-forget task, where it leaves a worktree behind and no card.
    log.warning("fork workspace: git worktree add could not run: %s", e)
    return None
  if added.returncode != 0:
    log.warning("fork workspace: git worktree add failed: %s",
                (added.stderr or added.stdout).strip()[:400])
    return None

  # `git rev-parse --show-toplevel` resolves symlinks (e.g. macOS
  # /var → /private/var) while the caller's project_dir may not, so compare
  # REAL paths — a lexical relpath across the two spellings escapes the
  # worktree with a pile of `..` (caught by the smoke test, 2026-12-10).
  real_project = os.path.realpath(project)
  rel = os.path.relpath(real_project, os.path.realpath(top))
  if rel == os.curdir or rel.startswith(os.pardir):
    cwd = path
  else:
    cwd = os.path.join(path, rel)
  os.makedirs(cwd, exist_ok=True)
  _copy_untracked(project, cwd)
  # Commit the exact starting state as the branch's baseline. Without this the
  # snapshot's own pre-existing untracked files would be reported (and
  # committed) as "the fork changed them", and the fork would begin with a
  # dirty `git status`. Everything after this point is the fork's doing.
  base = _baseline_commit(path, base)

  ws = ForkWorkspace(
    path=cwd, project=project, branch=branch,
    worktree_top=path, base=base,
    add_dirs=_git_write_roots(path),
    meta_path=meta_path,
  )
  _write_meta(ws)
  return ws


def _git_write_roots(worktree: str) -> tuple[str, ...]:
  """The git directory a fork's Bash may write: its own, and nothing shared.

  This list is the OS sandbox's writable-root set for a branch, so it only
  BINDS the ``/fork --isolated`` mode. A DEFAULT (inheriting) ``/fork`` runs
  with no sandbox at all, so for it ``add_dirs`` is inert and the guarantees
  below hold by the branch's own directive, not by the OS — a default branch
  that ignores its instructions CAN touch the live repo. Keep that in mind
  before relying on shared-refs immutability for anything but `--isolated`.

  Under the sandbox: a linked worktree needs to refresh its own index, which
  lives in the per-worktree git dir under ``<common>/worktrees/<name>/``. The
  repo's SHARED ``objects`` / ``refs`` / ``logs`` are deliberately NOT
  writable: a fork could then ``git update-ref refs/heads/main`` or delete a
  real branch, and those are the user's history, not the snapshot's. Reading
  them still works (the sandbox confines writes, not reads), so
  status/diff/log need nothing more. The consequence — a confined fork cannot
  stage or commit — is by design: the daemon makes the commit when the fork
  closes. ``hooks`` and ``config`` are excluded for the same reason as
  before: a write into either is not metadata, it is code (or the redirection
  of it) the user's repo would execute later.
  """
  roots: list[str] = []
  own = _git_out(worktree, "rev-parse", "--git-dir").strip()
  if own:
    own_abs = os.path.abspath(os.path.join(worktree, own))
    if os.path.isdir(own_abs):
      roots.append(own_abs)
  return tuple(roots)


def _baseline_commit(path: str, base: str) -> str:
  """Commit the snapshot as the fork branch's starting point; return its sha."""
  _git_ok(path, "add", "-A")
  done = _run([
    "git", "-C", path,
    "-c", "user.name=nemo", "-c", "user.email=nemo@localhost",
    # --no-verify: the repo's pre-commit hook may lint/test the whole tree.
    # It is the user's policy for THEIR commits, not ours — and here it would
    # leave a dirty window at fork creation (and a failed commit at close).
    "commit", "--allow-empty", "--quiet", "--no-verify",
    "-m", "nemo fork: baseline snapshot",
  ])
  if done.returncode != 0:
    log.warning("fork workspace: baseline commit failed: %s",
                (done.stderr or done.stdout).strip()[:300])
    return base
  return _git_out(path, "rev-parse", "HEAD").strip() or base


def _copy_untracked(project: str, dst_root: str) -> None:
  """Carry untracked (non-ignored) files into the snapshot.

  ``git stash create`` covers the index and tracked working tree only, so a
  fork would otherwise miss a brand-new file the user just wrote.
  """
  out = _git_out(project, "ls-files", "--others", "--exclude-standard", "-z")
  if not out:
    return
  for rel in out.split("\0"):
    if not rel:
      continue
    src = os.path.join(project, rel)
    if not os.path.isfile(src):
      continue  # empty dirs / vanished files carry no content
    dst = os.path.join(dst_root, rel)
    try:
      os.makedirs(os.path.dirname(dst), exist_ok=True)
      shutil.copy2(src, dst)
    except OSError as e:
      log.warning("fork workspace: could not copy untracked %s: %s", rel, e)


def _write_meta(ws: ForkWorkspace) -> None:
  """Record enough for ``sweep`` to reclaim this workspace after a restart.

  Written NEXT TO the workspace (``<root>/<id>.json``), never inside it: a
  metadata file in the snapshot would show up in the fork's ``git status``
  and be swept into its commit."""
  if not ws.meta_path:
    return
  try:
    with open(ws.meta_path, "w", encoding="utf-8") as f:
      json.dump({
        "project": ws.project, "worktree": ws.worktree_top,
        "branch": ws.branch, "base": ws.base,
        "created": int(time.time()),
        # Owner pid: a second daemon for the same chat (the launchd +
        # nohup double-daemon case) must not sweep a LIVE fork out from
        # under the daemon that is still running it.
        "pid": os.getpid(),
      }, f)
  except OSError as e:
    log.warning("fork workspace: could not write %s: %s", ws.meta_path, e)


def _pid_alive(pid: int) -> bool:
  """True if a process with this pid exists (for us or another uid)."""
  try:
    os.kill(pid, 0)
  except ProcessLookupError:
    return False
  except PermissionError:
    return True
  return True


def sweep(root: str) -> None:
  """Reclaim worktrees a previous daemon process left behind.

  Runs once per process (a re-entered main loop must not reap live forks).
  A worktree is removed only after committing whatever it holds, so the work
  survives on its branch. Anything else under the root is unrecognised and
  removed — it is not a fork workspace this module can account for.
  """
  if root in _swept_roots or not os.path.isdir(root):
    _swept_roots.add(root)
    return
  _swept_roots.add(root)
  try:
    names = sorted(os.listdir(root))
  except OSError as e:
    log.warning("fork workspace: cannot list %s to sweep it: %s", root, e)
    return
  for name in names:
    if name.endswith(".json"):
      continue
    path = os.path.join(root, name)
    if not os.path.isdir(path):
      continue
    meta = f"{path}.json"
    try:
      with open(meta, encoding="utf-8") as f:
        info = json.load(f)
    except (OSError, ValueError):
      log.warning("fork workspace: removing unrecognised leftover %s", path)
      shutil.rmtree(path, ignore_errors=True)
      _remove_quietly(meta)
      continue
    project = str(info.get("project") or "")
    if not project:
      log.warning("fork workspace: removing leftover with no project %s", path)
      shutil.rmtree(path, ignore_errors=True)
      _remove_quietly(meta)
      continue
    top = str(info.get("worktree") or path)
    owner = info.get("pid")
    if isinstance(owner, int) and owner != os.getpid() and _pid_alive(owner):
      # Another daemon still owns this workspace (duplicate daemons for one
      # chat do happen). Reclaiming it would commit a half-written snapshot
      # and delete the directory under a live fork.
      log.info("fork workspace: leaving %s alone — pid %s still owns it",
               path, owner)
      continue
    # One unreclaimable leftover (a git timeout, a permission change, a
    # corrupt repo) must not abort daemon startup: sweep runs from
    # ForkManager.__init__, so an escaping exception takes the whole bot down
    # before it answers a single message. Log it and keep going.
    try:
      ws = ForkWorkspace(
        path=str(path), project=project,
        branch=str(info.get("branch") or ""), worktree_top=top,
        base=str(info.get("base") or ""),
        # Without meta_path a reclaimed workspace left its <id>.json behind,
        # so the metadata of every crashed daemon accumulated under the root.
        meta_path=meta)
      ws.commit("nemo fork (recovered on daemon start)")
      ws.cleanup()
    except (OSError, subprocess.SubprocessError, ForkWorkspaceError) as e:
      log.warning("fork workspace: could not reclaim %s: %s", path, e)
      continue
    log.info("fork workspace: reclaimed leftover worktree %s", path)


def _remove_quietly(path: str) -> None:
  """Remove a metadata file; a missing one is normal, a failure is logged."""
  try:
    os.remove(path)
  except FileNotFoundError:
    pass
  except OSError as e:
    log.warning("fork workspace: could not remove %s: %s", path, e)


# -- helpers ----------------------------------------------------------------


def _run(cmd: list[str], cwd: str | None = None,
         timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
    env=_git_env())


# Variables that pin git to SOMEBODY ELSE'S repository. `git commit` exports
# GIT_INDEX_FILE (and friends) to its hooks; a hook that runs the test suite
# then made every nested `git -C <tmp>` operate on the outer repo's index
# ("fatal: .git/index: index file open failed: Not a directory"), failing
# 15 fork tests and blocking the commit. The daemon can be started from a
# similar wrapper, so its own git commands must not inherit them either.
_GIT_ENV_LEAKS = (
  "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
  "GIT_PREFIX", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _git_env() -> dict[str, str] | None:
  """The environment without a caller-imposed repo, or None to inherit."""
  if not any(k in os.environ for k in _GIT_ENV_LEAKS):
    return None
  env = dict(os.environ)
  for key in _GIT_ENV_LEAKS:
    env.pop(key, None)
  return env


def _git_out(cwd: str, *args: str) -> str:
  try:
    done = _run(["git", "-C", cwd, *args])
  except (OSError, subprocess.TimeoutExpired) as e:
    log.warning("git %s failed: %s", " ".join(args), e)
    return ""
  if done.returncode != 0:
    return ""
  return done.stdout


def _checked_git(cwd: str, *args: str) -> str:
  done = _run(["git", "-C", cwd, *args])
  if done.returncode:
    detail = (done.stderr or done.stdout).strip()
    raise ForkWorkspaceError(detail[:800] or f"git {args[0]} failed")
  return done.stdout.strip()


def _git_ok(cwd: str, *args: str) -> bool:
  try:
    return _run(["git", "-C", cwd, *args]).returncode == 0
  except (OSError, subprocess.TimeoutExpired) as e:
    log.warning("git %s failed: %s", " ".join(args), e)
    return False
