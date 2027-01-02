"""Standalone dictation using the daemon's Codex ChatGPT login."""

import asyncio
from email.utils import parsedate_to_datetime
import io
import json
import logging
import os
from pathlib import Path
import time
import wave

import httpx

log = logging.getLogger(__name__)


class DictationUnavailable(RuntimeError):
  """Do not send more audio to this provider during this meeting."""


def _login() -> tuple[str, str]:
  home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
  try:
    auth = json.loads((home / "auth.json").read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    log.info("Cannot read Codex login (%s)", type(exc).__name__)
    raise DictationUnavailable("无法读取 Codex 登录。") from exc
  if isinstance(auth, dict) and auth.get("auth_mode") in (None, "chatgpt"):
    tokens = auth.get("tokens")
    if isinstance(tokens, dict):
      token, account = tokens.get("access_token"), tokens.get("account_id")
      if isinstance(token, str) and token and isinstance(account, str) and account:
        return account, token
  raise DictationUnavailable("需要 Codex 的 ChatGPT 登录。")


def _retry_delay(response: httpx.Response) -> float:
  value = response.headers.get("Retry-After", "").strip()
  if not value:
    return 1.0
  try:
    if value.isdecimal():
      return float(value)
    return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
  except (ValueError, OverflowError, OSError, TypeError):
    log.warning("Invalid dictation Retry-After header")
    return 1.0


class CodexDictation:
  def __init__(self):
    self._account, _ = _login()
    self._rejected_token: str | None = None
    self._retry_at = 0.0

  async def __call__(self, pcm: bytes) -> str:
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
      wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
      wav.writeframes(pcm)
    response = await self._request(audio.getvalue())
    result = response.json()
    if not isinstance(result, dict) or not isinstance(result.get("text"), str):
      raise ValueError("Missing Codex dictation text")
    return result["text"].strip()

  async def _request(self, audio: bytes) -> httpx.Response:
    for _ in range(2):
      delay = self._retry_at - time.monotonic()
      if delay > 5:
        # Let another provider handle this clip instead of blocking the queue.
        raise RuntimeError("Codex dictation cooling down")
      if delay > 0:
        await asyncio.sleep(delay)
      account, token = _login()
      if account != self._account:
        raise DictationUnavailable("Codex 账号已切换。")
      if token == self._rejected_token:
        raise RuntimeError("Waiting for Codex login refresh")
      response = await self._post(token, audio)
      if response.status_code == 401:
        # Codex owns refresh. Never resend with an already rejected token.
        self._rejected_token = token
      elif response.status_code == 429:
        self._retry_at = time.monotonic() + _retry_delay(response)
      else:
        break
    if not response.is_success:
      error = DictationUnavailable if response.status_code in (402, 403, 404) else RuntimeError
      raise error(f"Codex dictation HTTP {response.status_code}")
    return response

  async def _post(self, token: str, audio: bytes) -> httpx.Response:
    try:
      async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        return await client.post(
          "https://chatgpt.com/backend-api/transcribe",
          headers={"Authorization": f"Bearer {token}", "ChatGPT-Account-Id": self._account,
                   "originator": "codex_cli_rs"},
          files={"file": ("audio.wav", audio, "audio/wav")},
        )
    except httpx.HTTPError as exc:
      # Transport errors may contain header values.
      raise RuntimeError(f"Codex dictation transport error ({type(exc).__name__})") from exc
