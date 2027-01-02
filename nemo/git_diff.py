"""Read the current project's tracked changes without modifying the index."""

import asyncio
import logging

from .fork_workspace import _git_env

log = logging.getLogger(__name__)
_MAX_BYTES = 160_000


async def read_diff(directory: str) -> tuple[str, str]:
  """Return patch and an optional status to display after it."""
  try:
    proc = await asyncio.create_subprocess_exec(
      "git", "--no-optional-locks", "-c", "core.quotePath=false", "diff",
      "--no-ext-diff", "--no-textconv", "--no-color", "--relative",
      "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short",
      "--shortstat", "--patch", "HEAD", "--", ".",
      cwd=directory, env=_git_env(), stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.DEVNULL)
    assert proc.stdout is not None
    data = bytearray()
    try:
      async with asyncio.timeout(15):
        while len(data) <= _MAX_BYTES:
          chunk = await proc.stdout.read(16384)
          if not chunk:
            break
          data.extend(chunk)
        if len(data) > _MAX_BYTES:
          return "", f"变更内容超过 {_MAX_BYTES:,} 字节的上限，无法显示 diff。"
        if await proc.wait():
          return "", "Cannot read git diff. Check that this project has a Git commit."
    finally:
      if proc.returncode is None:
        proc.kill()
        await proc.communicate()
  except (OSError, TimeoutError) as exc:
    log.warning("Cannot read git diff in %s: %s", directory, exc)
    return "", "Could not run git diff in the current project."
  if not data:
    return "", "No staged or unstaged changes to tracked files."
  return data.decode(errors="replace"), ""
