"""Resolve Nemo and Codex visualization references for Lark delivery."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import lzstring

log = logging.getLogger(__name__)

VISUALIZE_OPEN = "visualize"
_VISUALIZE_CLOSE = ""
_FENCE_RE = re.compile(r"^ {0,3}(?P<run>`{3,}|~{3,})(?P<info>[^\r\n]*)$")
_TITLE_MARKUP_RE = re.compile(r"[\[\]<>\\`*_\x00-\x1f\x7f]+")
_PREPARING = "Preparing interactive preview…"
_INVALID_REFERENCE = "Interactive preview unavailable (invalid reference)."
_MAX_HTML_BYTES = 1_000_000
_MAX_THUMBNAIL_BYTES = 10 * 1024 * 1024
# Keep the nested AppLink near the size tested in Lark, including when the
# preview has to fall back to Markdown links in a turn card.
_MAX_LINK_LENGTH = 6_500
_SHARE_ENDPOINT = "https://api2.livecodes.io/share"
_SHARE_ID = re.compile(rb"[A-Za-z0-9_-]{11}")

VISUALIZATION_HINT = (
  "For an interactive preview in this conversation, save a compact, self-contained "
  "HTML file in the current working directory. Return a top-level visualize fence "
  "with a workspace-relative path and a short title.\n\n"
  "```visualize\n"
  '{"path":"preview.html","title":"Countdown","description":"Start or pause the timer.",'
  '"button_label":"Open countdown"}\n'
  "```\n"
  "Only path is required. The card uses a built-in icon by default. "
  "If a suitable PNG, JPEG or WebP image already exists in the workspace, "
  "you can include its path as thumbnail and a short thumbnail_alt. "
  "Nemo renders the preview as a Lark card. For a preview-only reply, return just "
  "the fence. Small previews embed the HTML in the URL. Oversized previews are uploaded "
  "to LiveCodes and cannot be deleted. Anyone with the link can read the source. "
  "Never include secrets or private data. "
  "Use plain HTML, CSS and JavaScript that run independently of agent host APIs."
)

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


def _render_references[T](
  text: str, render: Callable[[str], T], *, streaming: bool = False,
) -> list[str | T]:
  """Map standalone legacy references and visualization fences outside code."""
  if "" not in text and "visualize" not in text:
    return [text]
  out: list[str | T] = []
  fence = ""
  payload_lines: list[str] | None = None
  for line in text.splitlines(keepends=True):
    body = line.rstrip("\r\n")
    ending = line[len(body):]
    match = _FENCE_RE.fullmatch(body)
    if match:
      run = match["run"]
      info = match["info"].strip()
      if not fence:
        fence = run
        if info == "visualize" and body.startswith(run):
          payload_lines = []
          continue
      elif run.startswith(fence) and not info:
        fence = ""
        if payload_lines is not None:
          out.extend((render("".join(payload_lines)), ending))
          payload_lines = None
          continue
    if payload_lines is not None:
      payload_lines.append(line)
      continue
    if fence or match:
      out.append(line)
      continue
    stripped = body.strip()
    prose = not body.startswith(("    ", "\t"))
    if prose and stripped.startswith(VISUALIZE_OPEN):
      payload = stripped.removeprefix(VISUALIZE_OPEN)
      if payload.endswith(_VISUALIZE_CLOSE):
        out.extend((render(payload.removesuffix(_VISUALIZE_CLOSE)), ending))
      else:
        out.append((_PREPARING if streaming else _INVALID_REFERENCE) + ending)
    elif prose and streaming and stripped and VISUALIZE_OPEN.startswith(stripped):
      out.append(ending)
    else:
      out.append(line)
  if payload_lines is not None:
    out.append(_PREPARING if streaming else _INVALID_REFERENCE)
  return out


def preview_text(text: str) -> str:
  return "".join(_render_references(text, lambda _: _PREPARING, streaming=True))


@dataclass(frozen=True)
class Preview:
  title: str
  app_link: str
  browser_url: str
  description: str = ""
  button_label: str = ""
  thumbnail: tuple[str, bytes] | None = None
  thumbnail_alt: str = ""

  def as_markdown(self) -> str:
    return f"[{self.title}]({self.app_link}) · [Browser]({self.browser_url})"


type _LinkCache = dict[bytes, tuple[str, str] | str]


def prepare_parts(parts: list[str], working_dir: str) -> list[list[str | Preview]]:
  # A steered turn can reference the same project in several answer segments.
  links: _LinkCache = {}
  return [prepare_answer(part, working_dir, links) for part in parts]


def prepare_answer(
  text: str, working_dir: str, links: _LinkCache | None = None,
) -> list[str | Preview]:
  projects = {} if links is None else links

  @cache
  def resolve(payload: str) -> Preview | str:
    return _resolve_reference(payload, working_dir, projects)

  return _render_references(text, resolve)


class _PreviewUnavailable(ValueError):
  pass


def _read_workspace_file(
  path_text: str, working_dir: str, suffixes: tuple[str, ...], max_bytes: int, label: str,
) -> tuple[str, bytes]:
  if not working_dir:
    raise _PreviewUnavailable("workspace unavailable")
  root = Path(working_dir).resolve(strict=True)
  path = (root / path_text).resolve(strict=True)
  suffix = path.suffix.lower()
  if suffix not in suffixes or not path.is_relative_to(root):
    raise _PreviewUnavailable(f"{label} file is outside the workspace or has an unsupported type")
  fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  with os.fdopen(fd, "rb") as file:
    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
      raise _PreviewUnavailable(f"{label} source is not a regular file")
    content = file.read(max_bytes + 1)
  if len(content) > max_bytes:
    raise _PreviewUnavailable(f"{label} exceeds the preview size limit")
  return suffix, content


def _short_text(value: object, limit: int) -> str:
  return " ".join(value.split())[:limit].rstrip() if isinstance(value, str) else ""


def _read_thumbnail(value: object, working_dir: str) -> tuple[str, bytes] | None:
  if not isinstance(value, str) or not value:
    return None
  try:
    return _read_workspace_file(
      value, working_dir, (".png", ".jpg", ".jpeg", ".webp"),
      _MAX_THUMBNAIL_BYTES, "Thumbnail")
  except (OSError, RuntimeError, ValueError) as error:
    log.warning("Could not read interactive preview thumbnail (%s)", type(error).__name__)
    return None


def _share_project(project: bytes) -> str:
  # LiveCodes' hosted share service returns a plain-text ID, not a URL.
  request = Request(_SHARE_ENDPOINT, data=project,
                    headers={"Content-Type": "text/plain;charset=UTF-8", "User-Agent": "Captain-Nemo/1.0"})
  try:
    with urlopen(request, timeout=10) as response:
      share_id = response.read(64).strip()
  except HTTPError as error:
    error.close()
    log.warning("LiveCodes upload failed (HTTP %s)", error.code)
    raise _PreviewUnavailable(f"LiveCodes upload failed, HTTP {error.code}") from error
  except TimeoutError as error:
    log.warning("LiveCodes upload timed out")
    raise _PreviewUnavailable("LiveCodes upload timed out") from error
  except (OSError, HTTPException) as error:
    log.warning("LiveCodes upload failed (%s)", type(error).__name__)
    raise _PreviewUnavailable("LiveCodes upload failed") from error
  if not _SHARE_ID.fullmatch(share_id):
    log.warning("Invalid LiveCodes share ID")
    raise _PreviewUnavailable("invalid LiveCodes share ID")
  return share_id.decode("ascii")


def _preview_links(source: str) -> tuple[str, str]:
  browser_url = "https://livecodes.io/?" + urlencode({
    "x": source, "mode": "result", "loading": "eager",
  })
  app_link = "https://applink.larksuite.com/client/web_url/open?" + urlencode({
    "mode": "sidebar-semi", "max_width": "800", "url": browser_url,
  })
  return browser_url, app_link


class _InlineLimitExceeded(Exception):
  pass


def _inline_links(project: str) -> tuple[str, str] | None:
  # lzstring 1.0.4's compressToEncodedURIComponent uses this same encoder.
  # Stop on emitted characters, never on input size: repetitive HTML may fit.
  remaining = _MAX_LINK_LENGTH - len(_preview_links("code/")[1])

  def emit(index: int) -> str:
    nonlocal remaining
    char = lzstring.keyStrUriSafe[index]
    # '+' becomes '%2B' in the browser URL and '%252B' in the AppLink.
    remaining -= 5 if char == "+" else 1
    if remaining < 0:
      raise _InlineLimitExceeded
    return char

  try:
    encoded = lzstring._compress(project, 6, emit)
  except _InlineLimitExceeded:
    return None
  return _preview_links(f"code/{encoded}")


def _project_links(project: str, links: _LinkCache) -> tuple[str, str] | str:
  content = project.encode("ascii")
  key = sha256(content).digest()
  if key not in links:
    result = _inline_links(project)
    if result is None:
      try:
        result = _preview_links(f"id/{_share_project(content)}")
      except _PreviewUnavailable as error:
        # A timeout can happen after storage. Avoid a second permanent upload.
        links[key] = str(error)
        return links[key]
    links[key] = result if len(result[1]) <= _MAX_LINK_LENGTH else "LiveCodes link is too long"
  return links[key]


def _resolve_reference(payload: str, working_dir: str, links: _LinkCache) -> Preview | str:
  try:
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("path"), str) or not data["path"]:
      raise _PreviewUnavailable("invalid reference")
    _, content = _read_workspace_file(data["path"], working_dir, (".html",), _MAX_HTML_BYTES, "HTML")
    html = content.decode("utf-8")
    title = data.get("title")
    title = _TITLE_MARKUP_RE.sub(" ", title)[:80].strip() if isinstance(title, str) else ""
    label = title or "Interactive preview"
    config = {
      "title": label,
      "mode": "result",
      "markup": {"language": "html", "content": _BASE_STYLES + html},
    }
    project = json.dumps(config, separators=(",", ":"))
    result = _project_links(project, links)
    if isinstance(result, str):
      root = Path(working_dir).resolve()
      local = (root / data["path"]).resolve().relative_to(root)
      filename = _TITLE_MARKUP_RE.sub(" ", str(local))
      return f"Interactive preview unavailable ({result}). Local file: `{filename}`."
    browser_url, app_link = result
    return Preview(
      label, app_link, browser_url,
      description=_short_text(data.get("description"), 240),
      button_label=_short_text(data.get("button_label"), 48),
      thumbnail=_read_thumbnail(data.get("thumbnail"), working_dir),
      thumbnail_alt=_short_text(data.get("thumbnail_alt"), 120))
  except _PreviewUnavailable as error:
    return f"Interactive preview unavailable ({error})."
  except json.JSONDecodeError as error:
    log.debug("Invalid interactive preview reference: %s", error.msg)
    return _INVALID_REFERENCE
  except (OSError, RuntimeError, ValueError) as error:
    log.warning("Could not prepare interactive preview: %s", type(error).__name__)
    return "Interactive preview unavailable (HTML file could not be read)."
