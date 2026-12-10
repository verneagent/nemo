"""nemo-vision: describe a local image or video with a multimodal model.

Invoked from the coding agent's shell when it meets a ``[video: <path>]`` (or
``[image: <path>]``) marker that the active model cannot see on its own. It
wraps an OpenAI-compatible multimodal endpoint (Alibaba DashScope / Qwen by
default) and prints a plain-text description to stdout, so any coding agent —
vision-capable or not — can "look at" the media by running this command and
reading its output.

Config lives in ``~/.nemo/vision.json`` (same home as ``models.json``)::

    {
      "baseURL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
      "apiKey":  "{env:BAILIAN_API_KEY}",
      "model":   "qwen3-vl-plus"
    }

All fields are optional — missing ``baseURL`` / ``model`` fall back to the
defaults below. ``apiKey`` follows the models.json convention: ``{env:VAR}``
reads the secret from the environment (so it stays out of the file), any other
non-empty string is a literal key, and an absent ``apiKey`` falls back to
``$BAILIAN_API_KEY``. The endpoint is any OpenAI-compatible multimodal chat API
(Alibaba Cloud Bailian / 百炼 by default).
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error

from . import http_retry
from .types import JsonObject, JsonValue

_CONFIG_PATH = "~/.nemo/vision.json"
_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
_DEFAULT_MODEL = "qwen3-vl-plus"
_DEFAULT_QUESTION = "详细描述这个媒体文件的内容。"
_TIMEOUT_S = 300

# Mirrors presets.py: an apiKey of "{env:VARNAME}" resolves from the env.
_ENV_REF = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")

# Mime by extension. Video and image are the only content types the endpoint
# accepts; everything else is rejected up-front rather than sent and 400'd.
_VIDEO_MIME = {
  ".mp4": "video/mp4", ".mov": "video/quicktime", ".m4v": "video/x-m4v",
  ".avi": "video/x-msvideo", ".mkv": "video/x-matroska", ".webm": "video/webm",
  ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv",
}
_IMAGE_MIME = {
  ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
  ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
  ".heic": "image/heic", ".heif": "image/heif",
}


def _media_block(path: str) -> JsonObject:
  """Build the chat-completions content block for a local media file."""
  ext = os.path.splitext(path)[1].lower()
  with open(path, "rb") as fh:
    data = base64.b64encode(fh.read()).decode()
  if ext in _VIDEO_MIME:
    url = f"data:{_VIDEO_MIME[ext]};base64,{data}"
    return {"type": "video_url", "video_url": {"url": url}}
  if ext in _IMAGE_MIME:
    url = f"data:{_IMAGE_MIME[ext]};base64,{data}"
    return {"type": "image_url", "image_url": {"url": url}}
  raise SystemExit(
    f"nemo-vision: unsupported media extension {ext or '(none)'} "
    f"(want image or video)")


def _resolve_key(raw: JsonValue) -> str:
  """Resolve an apiKey value from vision.json.

  ``{env:VAR}`` reads ``$VAR``; any other non-empty string is a literal key;
  an absent/blank value falls back to ``$BAILIAN_API_KEY``.
  """
  if isinstance(raw, str) and raw.strip():
    token = raw.strip()
    m = _ENV_REF.match(token)
    return os.environ.get(m.group(1), "").strip() if m else token
  return os.environ.get("BAILIAN_API_KEY", "").strip()


def load_config(path: str = _CONFIG_PATH) -> tuple[str, str, str]:
  """Read (base_url, api_key, model) from vision.json, filling defaults."""
  raw: JsonObject = {}
  try:
    with open(os.path.expanduser(path), encoding="utf-8") as fh:
      loaded = json.load(fh)
    if isinstance(loaded, dict):
      raw = loaded
  except FileNotFoundError:
    pass
  except (OSError, json.JSONDecodeError) as exc:
    raise SystemExit(f"nemo-vision: cannot read {path}: {exc}")
  base = raw.get("baseURL")
  model = raw.get("model")
  base_url = base.strip() if isinstance(base, str) and base.strip() else _DEFAULT_BASE_URL
  model_id = model.strip() if isinstance(model, str) and model.strip() else _DEFAULT_MODEL
  return base_url.rstrip("/"), _resolve_key(raw.get("apiKey")), model_id


def helper_available(path: str = _CONFIG_PATH) -> bool:
  """Whether a usable API key resolves, i.e. running nemo-vision would have
  credentials. Some machines have no vision helper configured (no vision.json
  and no $BAILIAN_API_KEY); callers gate the [image:]/[video:] hints on this so
  the agent isn't told to run a tool that can't work."""
  return bool(load_config(path)[1])


def standing_hint(model_sees_images: bool, path: str = _CONFIG_PATH) -> str:
  """The standing nemo-vision capability note for the SYSTEM PROMPT, or '' if it
  doesn't apply. Returns text only for a text-only model (can't see images)
  with a vision helper configured.

  This belongs in the system prompt — emitted once per session and refreshed on
  each reconnect (so it tracks /model switches) — NOT appended to every user
  message. The per-attachment [image:]/[video:] hints in the channel layer stay
  separate: they point at a specific downloaded path and only fire when media
  is actually attached. This note covers the other case — an image the agent
  fetches mid-task (a URL, a scraped page, a screenshot it generated), where
  nothing rides in on the Lark message to advertise the helper."""
  if model_sees_images or not helper_available(path):
    return ""
  return (
    "You cannot see images or video directly. For ANY local image or video "
    "file you obtain during a task — downloaded, fetched from a URL, scraped "
    "from a page, or screenshotted — get a text description by running the "
    'shell command: nemo-vision "the-file-path" "the question to ask about '
    'it". Do not use the Read tool on image or video files. If nemo-vision '
    "is missing or fails, tell the user you cannot see the file — NEVER guess "
    "or describe its contents from surrounding context.")


def _log_retry(attempt: int, exc: BaseException) -> None:
  """Announce a retry on stderr — stdout is the description the agent reads."""
  print(
    f"[nemo-vision] 连接中断（{str(exc)[:80]}），"
    f"重试 {attempt + 1}/{http_retry.RETRY_ATTEMPTS}",
    file=sys.stderr)


def _transport_message(exc: http_retry.TransportError) -> str:
  """One line saying why the endpoint call gave up."""
  cause = exc.cause
  note = f"（已重试 {exc.attempts - 1} 次）" if exc.attempts > 1 else ""
  if isinstance(cause, urllib.error.HTTPError):
    return f"HTTP {cause.code}: {http_retry.error_body(cause, limit=500)}{note}"
  if isinstance(cause, urllib.error.URLError):
    return f"请求失败: {cause.reason}{note}"
  return f"连接被中断: {cause}{note}"


def _post(url: str, data: bytes, headers: dict[str, str]) -> str:
  """POST the media payload, retrying a connection the network cut short.

  This call is the one most likely to be cut: the body is a base64 image or
  video (megabytes), so the upload stays open long enough for the egress path
  to drop it. ``http_retry`` owns the rule; what used to happen here was a
  bare ``urlopen`` whose ``IncompleteRead`` escaped as a traceback.
  """
  try:
    return http_retry.request(
      url, data=data, headers=headers, method="POST", timeout=_TIMEOUT_S,
      on_retry=_log_retry)
  except http_retry.TransportError as exc:
    raise SystemExit(f"nemo-vision: {_transport_message(exc)}") from exc.cause


def _parse_body(text: str) -> JsonValue:
  try:
    return json.loads(text)
  except json.JSONDecodeError as exc:
    raise SystemExit(
      f"nemo-vision: 端点返回的不是合法 JSON（{exc.msg}）：{text[:200]!r}") from exc


def describe(path: str, question: str) -> str:
  """Send the media + question to the endpoint and return its text answer.

  Every failure leaves as ``SystemExit`` with a readable message — this CLI's
  caller is an agent reading stderr, not a Python traceback.
  """
  base, key, model = load_config()
  if not key:
    raise SystemExit(
      "nemo-vision: no API key — set apiKey in ~/.nemo/vision.json "
      "or export $BAILIAN_API_KEY")
  payload: JsonObject = {
    "model": model,
    "messages": [{
      "role": "user",
      "content": [_media_block(path), {"type": "text", "text": question}],
    }],
  }
  body_text = _post(
    f"{base}/chat/completions",
    json.dumps(payload).encode(),
    {
      "Authorization": f"Bearer {key}",
      "Content-Type": "application/json",
    },
  )
  return _extract_content(_parse_body(body_text))


def _extract_content(body: JsonValue) -> str:
  """Pull choices[0].message.content out of a chat-completions response."""
  if not isinstance(body, dict):
    raise SystemExit(f"nemo-vision: unexpected response: {body!r}")
  choices = body.get("choices")
  if not isinstance(choices, list) or not choices:
    raise SystemExit(f"nemo-vision: no choices in response: {body!r}")
  first = choices[0]
  message = first.get("message") if isinstance(first, dict) else None
  content = message.get("content") if isinstance(message, dict) else None
  if not isinstance(content, str) or not content.strip():
    raise SystemExit(f"nemo-vision: empty content in response: {body!r}")
  return content.strip()


def main() -> None:
  args = sys.argv[1:]
  if not args or args[0] in ("-h", "--help"):
    raise SystemExit("usage: nemo-vision <image-or-video-path> [question]")
  path = os.path.expanduser(args[0])
  if not os.path.isfile(path):
    raise SystemExit(f"nemo-vision: file not found: {path}")
  question = " ".join(args[1:]).strip() or _DEFAULT_QUESTION
  # describe() already exits with a readable message for every failure mode:
  # missing key, unsupported extension, HTTP error, cut connection, bad JSON.
  print(describe(path, question))


if __name__ == "__main__":
  main()
