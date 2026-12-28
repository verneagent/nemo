"""Convert Codex visualization references into shareable Lark links."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import stat
from collections.abc import Callable
from urllib.parse import urlencode

from lzstring import LZString

log = logging.getLogger(__name__)

VISUALIZE_OPEN = "visualize"
_VISUALIZE_CLOSE = ""
_FENCE_RE = re.compile(r"^ {0,3}(?P<run>`{3,}|~{3,})(?P<info>[^\r\n]*)$")
_TITLE_MARKUP_RE = re.compile(r"[\[\]<>\\`*_\x00-\x1f\x7f]+")
_MAX_HTML_BYTES = 1_000_000
# Keep the nested AppLink near the size tested in Lark and leave space in the
# CardKit payload for the browser link and the rest of the answer.
_MAX_LINK_LENGTH = 6_500

_BASE_STYLES = """<style>
:root{color-scheme:light dark;--background:Canvas;--foreground:CanvasText;
--card:Canvas;--card-foreground:CanvasText;--muted:ButtonFace;--muted-foreground:GrayText;
--border:ButtonBorder;--primary:Highlight;--primary-foreground:HighlightText;
--blue:Highlight;--viz-series-1:#4377df;--viz-series-2:#cf5e56;
--viz-series-3:#2b9364;--viz-series-4:#8c61c1;--viz-series-5:#bf851c;--viz-series-6:#397e96}
body{margin:0;padding:12px;background:Canvas;color:CanvasText;font:16px system-ui,sans-serif}
.btn{font:inherit;min-height:36px;padding:4px 12px;border:1px solid ButtonBorder;border-radius:8px;cursor:pointer}
.btn-primary{background:Highlight;color:HighlightText}.btn:disabled{opacity:.55;cursor:default}
.text-small{font-size:.875em}.text-muted{color:GrayText}.tabular-nums{font-variant-numeric:tabular-nums}
</style>"""


def _replace_references(text: str, render: Callable[[str], str], *, streaming: bool = False) -> str:
  """Map standalone references and preserve fenced code examples."""
  if "" not in text:
    return text
  out: list[str] = []
  fence = ""
  for line in text.splitlines(keepends=True):
    body = line.rstrip("\r\n")
    ending = line[len(body):]
    if match := _FENCE_RE.fullmatch(body):
      run = match["run"]
      if not fence:
        fence = run
      elif run.startswith(fence) and not match["info"].strip():
        fence = ""
      out.append(line)
      continue
    stripped = body.strip()
    prose = not fence and not body.startswith(("    ", "\t"))
    if prose and stripped.startswith(VISUALIZE_OPEN):
      payload = stripped.removeprefix(VISUALIZE_OPEN)
      if payload.endswith(_VISUALIZE_CLOSE):
        out.append(render(payload.removesuffix(_VISUALIZE_CLOSE)) + ending)
      elif streaming:
        out.append("Preparing interactive preview…" + ending)
      else:
        out.append("Interactive preview unavailable (invalid reference)." + ending)
    elif prose and streaming and stripped and VISUALIZE_OPEN.startswith(stripped):
      out.append(ending)
    else:
      out.append(line)
  return "".join(out)


def preview_text(text: str) -> str:
  return _replace_references(text, lambda _: "Preparing interactive preview…", streaming=True)


def render_answer(text: str, working_dir: str) -> str:
  return _replace_references(text, lambda payload: _render_reference(payload, working_dir))


class _PreviewUnavailable(ValueError):
  pass


def _read_html(path_text: str, working_dir: str) -> str:
  if not working_dir:
    raise _PreviewUnavailable("workspace unavailable")
  root = Path(working_dir).resolve(strict=True)
  path = (root / path_text).resolve(strict=True)
  if path.suffix.lower() != ".html" or not path.is_relative_to(root):
    raise _PreviewUnavailable("HTML file is outside the workspace or has an unsupported type")
  fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  with os.fdopen(fd, "rb") as file:
    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
      raise _PreviewUnavailable("HTML source is not a regular file")
    html = file.read(_MAX_HTML_BYTES + 1)
  if len(html) > _MAX_HTML_BYTES:
    raise _PreviewUnavailable("HTML exceeds the preview size limit")
  return html.decode("utf-8")


def _render_reference(payload: str, working_dir: str) -> str:
  try:
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("path"), str) or not data["path"]:
      raise _PreviewUnavailable("invalid reference")
    html = _read_html(data["path"], working_dir)
    title = data.get("title")
    title = _TITLE_MARKUP_RE.sub(" ", title)[:80].strip() if isinstance(title, str) else ""
    label = title or "Open interactive preview"
    config = {
      "title": label,
      "mode": "result",
      "markup": {"language": "html", "content": _BASE_STYLES + html},
    }
    encoded = LZString.compressToEncodedURIComponent(json.dumps(config, separators=(",", ":")))
    browser_url = "https://livecodes.io/?" + urlencode({
      "x": f"code/{encoded}", "mode": "result", "loading": "eager",
    })
    app_link = "https://applink.larksuite.com/client/web_url/open?" + urlencode({
      "mode": "sidebar-semi", "max_width": "800", "url": browser_url,
    })
    if len(app_link) > _MAX_LINK_LENGTH:
      raise _PreviewUnavailable("LiveCodes link is too long")
    return f"[{label}]({app_link}) · [Browser]({browser_url})"
  except _PreviewUnavailable as error:
    return f"Interactive preview unavailable ({error})."
  except (OSError, RuntimeError, ValueError) as error:
    log.warning("Could not prepare Codex interactive preview: %s", type(error).__name__)
    return "Interactive preview unavailable (HTML file could not be read)."
