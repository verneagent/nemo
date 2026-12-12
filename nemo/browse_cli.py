"""nemo-browse: read a page the way a browser sees it.

A plain HTTP fetch returns the raw HTML; on a JS-rendered page or behind a
consent wall that is not the content anyone meant. This CLI asks the local
``nemo-browserq`` service to render the URL and print the visible text, so
the agent can read such a page without launching a browser itself (the OS
sandbox forbids that).

    nemo-browse https://example.com --max-chars 8000
    nemo-browse --json "https://news.ycombinator.com/"
"""

from __future__ import annotations

import json
import sys

from .search import SearchError, browser_fetch

_USAGE = (
  'usage: nemo-browse <url> [--max-chars N] [--json]\n'
  "  needs the local browser service: nemo-browserq (or the launchd agent)"
)


def _parse_args(args: list[str]) -> tuple[str, int, bool]:
  url = ""
  max_chars = 20000
  as_json = False
  index = 0
  while index < len(args):
    arg = args[index]
    if arg == "--json":
      as_json = True
    elif arg in ("-n", "--max-chars"):
      index += 1
      if index >= len(args):
        raise SystemExit(_USAGE)
      try:
        max_chars = int(args[index])
      except ValueError as exc:
        raise SystemExit(f"nemo-browse: --max-chars 需要整数: {exc}") from exc
    elif arg.startswith("--max-chars="):
      try:
        max_chars = int(arg.split("=", 1)[1])
      except ValueError as exc:
        raise SystemExit(f"nemo-browse: --max-chars 需要整数: {exc}") from exc
    elif arg in ("-h", "--help"):
      raise SystemExit(_USAGE)
    else:
      url = arg
    index += 1
  if not url:
    raise SystemExit(_USAGE)
  return url, max_chars, as_json


def main() -> None:
  url, max_chars, as_json = _parse_args(sys.argv[1:])
  try:
    data = browser_fetch(url, max_chars)
  except SearchError as exc:
    raise SystemExit(f"nemo-browse: {exc}") from exc
  if as_json:
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return
  print(f"{data.get('title') or ''}")
  print(f"{data.get('url')}")
  print()
  print(data.get("text", ""))
  if data.get("truncated"):
    print(f"\n…（已截断到 {max_chars} 字符）")


if __name__ == "__main__":
  main()
