import asyncio
import subprocess

from nemo import git_diff


def test_diff_includes_index_and_worktree_only_inside_project(tmp_path, monkeypatch):
  def git(*args):
    subprocess.run(["git", *args], cwd=tmp_path, check=True, env=git_diff._git_env())

  git("init", "-q")
  project = tmp_path / "project"
  project.mkdir()
  tracked = project / "tracked"
  tracked.write_text("before\n")
  git("add", ".")
  git("-c", "user.name=Nemo", "-c", "user.email=test@example.com", "commit", "-qm", "base")
  monkeypatch.setenv("GIT_DIR", "/missing")
  assert asyncio.run(git_diff.read_diff(str(project)))[1].startswith("No staged")
  (tmp_path / "outside").write_text("outside\n")
  tracked.write_text("staged\n")
  git("add", ".")
  tracked.write_text("staged\nworking\n")
  (project / "untracked").write_text("secret")
  patch, status = asyncio.run(git_diff.read_diff(str(project)))
  assert not status
  assert "-before\n+staged\n+working\n" in patch
  assert "outside" not in patch and "secret" not in patch
  tracked.write_text("huge\n" * 100000)
  patch, status = asyncio.run(git_diff.read_diff(str(project)))
  assert not patch and "无法显示 diff" in status


def test_diff_outside_git(tmp_path):
  patch, status = asyncio.run(git_diff.read_diff(str(tmp_path)))
  assert not patch and "Cannot read git diff" in status
