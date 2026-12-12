"""nemo-search: print real web search results on stdout.

The agent runs this as a Bash tool when ``WebSearch`` is denied (the deny
reason names the command). Output is plain markdown — title, URL, snippet
per result — so the model can read it without any parsing.

    nemo-search "豆包实时语音 价格" --count 5
    nemo-search --json "qwen omni pricing"
    nemo-search --backend browser --engine startpage "uncensored query"
"""

from __future__ import annotations

import json
import sys

from .search import (
  _DEFAULT_COUNT,
  _MAX_COUNT,
  SearchError,
  SearchResult,
  format_results,
  search,
)

_USAGE = (
  'usage: nemo-search "<query>" [--count N] [--json]\n'
  '                  [--backend brave|ddg|searxng|browser] [--engine NAME]\n'
  "  backend/config: ~/.nemo/search.json (brave | ddg | searxng | browser),\n"
  "  override with NEMO_SEARCH_BACKEND\n"
  "  browser engines: " + "startpage, bing, google, duckduckgo, brave")


_BACKEND_NAMES = ("brave", "ddg", "searxng", "browser")


def _parse_args(args: list[str]) -> tuple[str, int, bool, str | None,
                                          str | None]:
  query_parts: list[str] = []
  count = _DEFAULT_COUNT
  as_json = False
  backend: str | None = None
  engine: str | None = None
  index = 0
  while index < len(args):
    arg = args[index]
    if arg == "--json":
      as_json = True
    elif arg in ("--backend", "--engine"):
      index += 1
      if index >= len(args):
        raise SystemExit(_USAGE)
      value = args[index].strip().lower()
      if arg == "--backend":
        if value not in _BACKEND_NAMES:
          raise SystemExit(_USAGE)
        backend = value
      else:
        engine = value
    elif arg.startswith("--backend=") or arg.startswith("--engine="):
      key, value = arg.split("=", 1)
      value = value.strip().lower()
      if key == "--backend":
        if value not in _BACKEND_NAMES:
          raise SystemExit(_USAGE)
        backend = value
      else:
        engine = value
    elif arg in ("-n", "--count"):
      index += 1
      if index >= len(args):
        raise SystemExit(_USAGE)
      try:
        count = int(args[index])
      except ValueError as exc:
        raise SystemExit(f"nemo-search: --count 需要整数: {exc}") from exc
    elif arg.startswith("--count="):
      try:
        count = int(arg.split("=", 1)[1])
      except ValueError as exc:
        raise SystemExit(f"nemo-search: --count 需要整数: {exc}") from exc
    elif arg in ("-h", "--help"):
      raise SystemExit(_USAGE)
    else:
      query_parts.append(arg)
    index += 1
  query = " ".join(query_parts).strip()
  if not query:
    raise SystemExit(_USAGE)
  return (query, max(1, min(count, _MAX_COUNT)), as_json, backend, engine)


def _to_json(results: list[SearchResult]) -> str:
  return json.dumps(
    [{"title": r.title, "url": r.url, "description": r.description}
     for r in results],
    ensure_ascii=False, indent=2)


def main() -> None:
  query, count, as_json, backend, engine = _parse_args(sys.argv[1:])
  try:
    results = search(query, count, backend=backend, engine=engine)
  except SearchError as exc:
    raise SystemExit(f"nemo-search: {exc}") from exc
  print(_to_json(results) if as_json else format_results(results))


if __name__ == "__main__":
  main()
