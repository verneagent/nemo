"""Lark IM API client — send, update, download messages."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

from ..types import JsonObject

BASE_URL = "https://open.larksuite.com/open-apis"


class HTTPErrorWithBody(urllib.error.HTTPError):
  """An HTTPError whose response body has already been consumed.

  ``urllib`` lets you read an error body only once, and ``_request`` reads
  it to attempt JSON parsing. When the body isn't JSON — e.g. an edge /
  CDN / WAF 403 in front of Lark, which returns no application-layer
  ``code`` — we re-raise this subclass carrying the decoded body and the
  request id so auth-error callers can LOG *why* instead of just the bare
  status code. Subclassing HTTPError keeps ``except urllib.error.HTTPError``
  callers working unchanged.
  """

  def __init__(self, orig: urllib.error.HTTPError, body: str) -> None:
    super().__init__(orig.filename, orig.code, orig.msg, orig.headers, None)
    self.body_text = body
    hdrs = orig.headers
    get = hdrs.get if hdrs is not None else (lambda *_a, **_k: "")
    self.request_id = get("X-Request-Id") or get("x-request-id") or ""
    self.server = get("Server") or ""

  def read(self, *_args: object, **_kwargs: object) -> bytes:
    # The underlying stream was already drained upstream; serve the cached
    # copy so a second reader doesn't get an empty body.
    return self.body_text.encode("utf-8", "replace")


def _request(url: str, token: str, payload: JsonObject | None = None,
             method: str = "GET", timeout: int = 30, *, preserve_transient_status: bool = False) -> JsonObject:
  """Make an authenticated request to Lark API."""
  headers = {"Authorization": f"Bearer {token}"}
  data = None
  if payload is not None:
    headers["Content-Type"] = "application/json"
    data = json.dumps(payload).encode()
    if method == "GET":
      method = "POST"
  req = urllib.request.Request(url, data=data, headers=headers, method=method)
  try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
      return json.loads(resp.read())
  except urllib.error.HTTPError as e:
    raw = e.read()
    if preserve_transient_status and (e.code == 429 or e.code >= 500):
      raise HTTPErrorWithBody(e, raw.decode("utf-8", "replace")) from e
    try:
      return json.loads(raw)
    except Exception:
      # Non-JSON error body (edge/gateway 403, HTML, empty). Preserve it on
      # the exception so the caller's log can explain the failure.
      raise HTTPErrorWithBody(e, raw.decode("utf-8", "replace")) from e


# ---------------------------------------------------------------------------
# Message operations
# ---------------------------------------------------------------------------

def _card_without_schema(card: JsonObject) -> JsonObject:
  """Strip 'schema' from a card dict (workaround for Lark 230099 on Card V2)."""
  return {k: v for k, v in card.items() if k != "schema"}


def send_card(token: str, chat_id: str, card: JsonObject) -> str:
  """Send an interactive card message. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  candidates = [card]
  if "schema" in card:
    # Fallback: strip schema when Lark's universal-card service returns 230099.
    candidates.append(_card_without_schema(card))
  data: JsonObject = {}
  for c in candidates:
    payload = {
      "receive_id": chat_id,
      "msg_type": "interactive",
      "content": json.dumps(c),
    }
    for attempt in range(3):
      data = _request(url, token, payload)
      if data.get("code") == 0:
        return data["data"]["message_id"]
      if data.get("code") == 230099:
        break  # try next candidate immediately
      if attempt < 2:
        time.sleep(1)
  raise RuntimeError(f"Failed to send card: {data}")


def update_card(token: str, message_id: str, card: JsonObject) -> None:
  """PATCH an existing card message."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}"
  candidates = [card]
  if "schema" in card:
    # Fallback: strip schema when Lark's universal-card service returns 230099.
    candidates.append(_card_without_schema(card))
  data: JsonObject = {}
  for c in candidates:
    payload = {"msg_type": "interactive", "content": json.dumps(c)}
    data = _request(url, token, payload, method="PATCH")
    if data.get("code") == 0:
      return
    if data.get("code") != 230099:
      break  # non-recoverable error, stop trying
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to update card: {data}")


class MessageSendError(RuntimeError):
  def __init__(self, operation: str, result: JsonObject):
    self.code = result.get("code")
    super().__init__(f"Failed to {operation}: {result}")


def send_text(token: str, chat_id: str, text: str, message_uuid: str = "") -> str:
  """Send a plain text message. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  payload = {
    "receive_id": chat_id,
    "msg_type": "text",
    "content": json.dumps({"text": text}),
  }
  if message_uuid:
    payload["uuid"] = message_uuid
    data = _request(url, token, payload, preserve_transient_status=True)
  else:
    data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise MessageSendError("send text", data)


def _markdown_post_content(markdown: str) -> str:
  return json.dumps({"zh_cn": {"content": [[{"tag": "md", "text": markdown}]]}})


def send_post(token: str, chat_id: str, markdown: str) -> str:
  """Send Markdown as a rich-text post. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  payload = {"receive_id": chat_id, "msg_type": "post",
             "content": _markdown_post_content(markdown)}
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to send Markdown post: {data}")


def edit_text(token: str, message_id: str, text: str) -> None:
  """Edit a text message in place via PUT."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}"
  payload = {
    "msg_type": "text",
    "content": json.dumps({"text": text}),
  }
  data = _request(url, token, payload, method="PUT")
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to edit text: {data}")


# ---------------------------------------------------------------------------
# User & chat info
# ---------------------------------------------------------------------------

def get_bot_info(token: str) -> JsonObject:
  """Get bot's own info (open_id, etc.)."""
  url = f"{BASE_URL}/bot/v3/info"
  data = _request(url, token)
  if data.get("code") != 0:
    raise RuntimeError(f"Bot info error: {data}")
  return data.get("bot", {})


def join_meeting(token: str, meeting_no: str) -> None:
  """Join by the public nine-digit meeting number as the Lark app bot."""
  response = _request(
    f"{BASE_URL}/vc/v1/bots/join", token,
    {"join_type": 1, "join_identify": {"meeting_no": meeting_no}}, timeout=10,
  )
  if response.get("code") != 0:
    raise RuntimeError(f"Lark {response.get('code')}: {response.get('msg', '')}")


def lookup_open_id_by_email(token: str, email: str) -> str | None:
  """Resolve email to Lark open_id."""
  url = f"{BASE_URL}/contact/v3/users/batch_get_id?user_id_type=open_id"
  data = _request(url, token, {"emails": [email]})
  if data.get("code") != 0:
    return None
  users = data.get("data", {}).get("user_list", [])
  if users and users[0].get("user_id"):
    return users[0]["user_id"]
  return None


def get_chat_info(token: str, chat_id: str) -> JsonObject:
  """Get chat group info."""
  url = f"{BASE_URL}/im/v1/chats/{chat_id}?user_id_type=open_id"
  data = _request(url, token)
  if data.get("code") != 0:
    return {}
  return data.get("data", {})


#: ``card_msg_content_type`` value that asks Lark for the card JSON that was
#: actually sent, instead of its lossy rendering (title + image placeholders).
CARD_MSG_USER_CONTENT = "user_card_content"


def get_message_items(token: str, message_id: str, *,
                      card_msg_content_type: str | None = None
                      ) -> list[JsonObject]:
  """Every item Lark returns for one message id, in order.

  One id can answer with MORE than one message: a merged forward
  (``msg_type == "merge_forward"``) comes back as its container FIRST — whose
  ``body.content`` is the literal placeholder ``"Merged and Forwarded
  Message"``, not JSON — followed by every forwarded message, each with its
  own body, ``chat_id`` and ``thread_id`` (verified live 2026-12-21 on a
  forwarded fork thread). Callers that need a forward's content must read the
  tail; :func:`get_message` keeps only the container.
  """
  url = f"{BASE_URL}/im/v1/messages/{message_id}"
  if card_msg_content_type:
    url += f"?card_msg_content_type={urllib.parse.quote(card_msg_content_type)}"
  data = _request(url, token)
  if data.get("code") != 0:
    # A non-zero code is an API failure, not an empty message. Callers treat
    # [] as "no text" and degrade silently, so name the failure here — a
    # rejected card_msg_content_type or a permission error would otherwise
    # look identical to a deleted message.
    log.warning("get_message(%s) failed: code=%s msg=%s",
                message_id, data.get("code"), data.get("msg", ""))
    return []
  items = data.get("data", {}).get("items", [])
  return [item for item in items if isinstance(item, dict)]


def get_message(token: str, message_id: str, *,
                card_msg_content_type: str | None = None) -> JsonObject:
  """Fetch a message by ID. Returns the message item dict.

  Interactive cards are lossy by default: Lark returns the *received-message*
  shape (a title plus image placeholders), so the body text a bot sent is
  unrecoverable. Passing ``card_msg_content_type="user_card_content"``
  returns the original card JSON instead (1.0 vs 2.0 told apart by the
  ``schema`` field). The parameter only affects card messages.

  A merged forward answers with several items and this returns the container
  only — use :func:`get_message_items` for the forwarded messages.
  """
  items = get_message_items(token, message_id,
                            card_msg_content_type=card_msg_content_type)
  return items[0] if items else {}


def delete_message(token: str, message_id: str) -> None:
  """Delete a message."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}"
  data = _request(url, token, method="DELETE")
  if data.get("code") not in (0, 230011):
    raise MessageSendError("delete message", data)


def create_pin(token: str, message_id: str) -> None:
  """Pin a message in its chat."""
  url = f"{BASE_URL}/im/v1/pins"
  data = _request(url, token, {"message_id": message_id})
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to pin message: {data}")


def delete_pin(token: str, message_id: str) -> None:
  """Unpin a message."""
  url = f"{BASE_URL}/im/v1/pins/{message_id}"
  _request(url, token, method="DELETE")


def list_pins(token: str, chat_id: str) -> list[JsonObject]:
  """List all pinned messages in a chat."""
  url = f"{BASE_URL}/im/v1/pins?chat_id={chat_id}"
  pins: list[JsonObject] = []
  page_token = ""
  for _ in range(10):
    req_url = url + (f"&page_token={page_token}" if page_token else "")
    data = _request(req_url, token)
    if data.get("code") != 0:
      break
    items = data.get("data", {}).get("items", [])
    pins.extend(items)
    if not data.get("data", {}).get("has_more"):
      break
    page_token = data["data"].get("page_token", "")
  return pins


def update_chat_info(token: str, chat_id: str,
                     fields: dict[str, str]) -> None:
  """Update chat group info (e.g. description)."""
  url = f"{BASE_URL}/im/v1/chats/{chat_id}"
  data = _request(url, token, fields, method="PUT")
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to update chat: {data}")


def list_bot_chats(token: str) -> list[JsonObject]:
  """List all chat groups the bot belongs to."""
  url = f"{BASE_URL}/im/v1/chats?user_id_type=open_id"
  chats: list[JsonObject] = []
  page_token = ""
  for _ in range(50):  # safety limit
    req_url = url + (f"&page_token={page_token}" if page_token else "")
    data = _request(req_url, token)
    if data.get("code") != 0:
      break
    items = data.get("data", {}).get("items", [])
    chats.extend(items)
    if not data.get("data", {}).get("has_more"):
      break
    page_token = data["data"].get("page_token", "")
  return chats


def get_chat_members(token: str, chat_id: str) -> list[JsonObject]:
  """Get all members of a chat group."""
  url = f"{BASE_URL}/im/v1/chats/{chat_id}/members?member_id_type=open_id"
  members: list[JsonObject] = []
  page_token = ""
  while True:
    req_url = url + (f"&page_token={page_token}" if page_token else "")
    data = _request(req_url, token)
    if data.get("code") != 0:
      break
    items = data.get("data", {}).get("items", [])
    members.extend(items)
    if not data.get("data", {}).get("has_more"):
      break
    page_token = data["data"].get("page_token", "")
  return members


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------

def download_image(token: str, message_id: str, image_key: str) -> str:
  """Download an image from a message. Returns local file path."""
  from ..config import tmp_dir
  url = f"{BASE_URL}/im/v1/messages/{message_id}/resources/{image_key}?type=image"
  img_dir = os.path.join(tmp_dir(), "nemo-images")
  os.makedirs(img_dir, exist_ok=True)
  path = os.path.join(img_dir, f"{image_key}.png")
  req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
  with urllib.request.urlopen(req, timeout=30) as resp:
    with open(path, "wb") as f:
      f.write(resp.read())
  return path


def download_file(token: str, message_id: str, file_key: str,
                  file_name: str = "") -> str:
  """Download a file from a message. Returns local file path."""
  from ..config import tmp_dir
  url = f"{BASE_URL}/im/v1/messages/{message_id}/resources/{file_key}?type=file"
  file_dir = os.path.join(tmp_dir(), "nemo-files")
  os.makedirs(file_dir, exist_ok=True)
  name = os.path.basename(file_name) if file_name else file_key
  path = os.path.join(file_dir, name)
  req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
  with urllib.request.urlopen(req, timeout=60) as resp:
    with open(path, "wb") as f:
      f.write(resp.read())
  return path


def add_reaction(token: str, message_id: str, emoji_type: str) -> str:
  """Add an emoji reaction to a message. Returns reaction_id."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reactions"
  try:
    data = _request(url, token, {"reaction_type": {"emoji_type": emoji_type}})
    return data.get("data", {}).get("reaction_id", "")
  except Exception:
    return ""


def remove_reaction(token: str, message_id: str, reaction_id: str) -> None:
  """Remove a reaction from a message."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reactions/{reaction_id}"
  try:
    _request(url, token, method="DELETE")
  except Exception as e:
    log.debug("Failed to remove reaction %s from %s: %s", reaction_id, message_id, e)


# ---------------------------------------------------------------------------
# Multipart upload helper
# ---------------------------------------------------------------------------

def _multipart_upload(url: str, token: str, fields: dict[str, str],
                      file_field: str, file_path: str,
                      timeout: int = 60) -> JsonObject:
  """Upload a file using multipart/form-data via urllib."""
  import mimetypes
  import uuid
  boundary = uuid.uuid4().hex
  lines: list[bytes] = []
  for key, value in fields.items():
    lines.append(f"--{boundary}\r\n".encode())
    lines.append(f"Content-Disposition: form-data; name=\"{key}\"\r\n\r\n".encode())
    lines.append(f"{value}\r\n".encode())
  file_name = os.path.basename(file_path)
  mime_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
  lines.append(f"--{boundary}\r\n".encode())
  lines.append(
    f"Content-Disposition: form-data; name=\"{file_field}\"; "
    f"filename=\"{file_name}\"\r\n".encode()
  )
  lines.append(f"Content-Type: {mime_type}\r\n\r\n".encode())
  with open(file_path, "rb") as f:
    lines.append(f.read())
  lines.append(f"\r\n--{boundary}--\r\n".encode())
  body = b"".join(lines)
  req = urllib.request.Request(url, data=body, method="POST", headers={
    "Authorization": f"Bearer {token}",
    "Content-Type": f"multipart/form-data; boundary={boundary}",
  })
  try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
      return json.loads(resp.read())
  except urllib.error.HTTPError as e:
    try:
      return json.loads(e.read())
    except Exception:
      raise e


# ---------------------------------------------------------------------------
# Image upload & send
# ---------------------------------------------------------------------------

def upload_image(token: str, path: str, image_type: str = "message") -> str:
  """Upload an image to Lark. Returns image_key.

  image_type: "message" for chat images, "avatar" for group avatars.
  """
  url = f"{BASE_URL}/im/v1/images"
  data = _multipart_upload(url, token, {"image_type": image_type}, "image", path)
  if data.get("code") == 0:
    return data["data"]["image_key"]
  raise RuntimeError(f"Failed to upload image: {data}")


def send_image(token: str, chat_id: str, image_key: str) -> str:
  """Send an image message. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  payload = {
    "receive_id": chat_id,
    "msg_type": "image",
    "content": json.dumps({"image_key": image_key}),
  }
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to send image: {data}")


# ---------------------------------------------------------------------------
# File upload & send
# ---------------------------------------------------------------------------

def upload_file(token: str, path: str, file_type: str = "stream") -> str:
  """Upload a file to Lark. Returns file_key."""
  url = f"{BASE_URL}/im/v1/files"
  file_name = os.path.basename(path)
  data = _multipart_upload(
    url, token, {"file_type": file_type, "file_name": file_name}, "file", path,
  )
  if data.get("code") == 0:
    return data["data"]["file_key"]
  raise RuntimeError(f"Failed to upload file: {data}")


def send_file(token: str, chat_id: str, file_key: str) -> str:
  """Send a file message. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  payload = {
    "receive_id": chat_id,
    "msg_type": "file",
    "content": json.dumps({"file_key": file_key}),
  }
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to send file: {data}")


# ---------------------------------------------------------------------------
# Reply message (thread)
# ---------------------------------------------------------------------------

def reply_message(
  token: str, message_id: str, text: str,
  reply_in_thread: bool = False,
  message_uuid: str = "",
) -> str:
  """Reply to a specific message. Returns message_id.

  When ``reply_in_thread`` is True, the reply joins (or starts) a
  message thread rooted at ``message_id``. In topic chats every message
  is already threaded, so the flag is a no-op there but still safe.
  """
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload: JsonObject = {
    "msg_type": "text",
    "content": json.dumps({"text": text}),
  }
  if reply_in_thread:
    payload["reply_in_thread"] = True
  if message_uuid:
    payload["uuid"] = message_uuid
    data = _request(url, token, payload, preserve_transient_status=True)
  else:
    data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise MessageSendError("reply message", data)


def reply_post(token: str, message_id: str, markdown: str) -> str:
  """Send a Markdown post inside the thread anchored at message_id."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload = {"msg_type": "post", "content": _markdown_post_content(markdown),
             "reply_in_thread": True}
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to reply with Markdown post: {data}")


def reply_card(
  token: str, message_id: str, card: JsonObject,
  reply_in_thread: bool = False,
) -> str:
  """Reply to a message with a card. Returns message_id.

  See ``reply_message`` for ``reply_in_thread`` semantics.
  """
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload: JsonObject = {
    "msg_type": "interactive",
    "content": json.dumps(card),
  }
  if reply_in_thread:
    payload["reply_in_thread"] = True
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to reply card: {data}")


def reply_image(
  token: str, message_id: str, image_key: str,
  reply_in_thread: bool = False,
) -> str:
  """Reply to a message with an image. Returns message_id.

  See ``reply_message`` for ``reply_in_thread`` semantics — used so a fork's
  ``nemo-send image`` lands in the fork's sub-thread instead of the main chat.
  """
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload: JsonObject = {
    "msg_type": "image",
    "content": json.dumps({"image_key": image_key}),
  }
  if reply_in_thread:
    payload["reply_in_thread"] = True
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to reply image: {data}")


def reply_file(
  token: str, message_id: str, file_key: str,
  reply_in_thread: bool = False,
) -> str:
  """Reply to a message with a file. Returns message_id. See ``reply_image``."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload: JsonObject = {
    "msg_type": "file",
    "content": json.dumps({"file_key": file_key}),
  }
  if reply_in_thread:
    payload["reply_in_thread"] = True
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to reply file: {data}")


def reply_card_in_thread(
  token: str, message_id: str, card: JsonObject,
) -> tuple[str, str]:
  """Reply with a card in a thread, returning (message_id, thread_id).

  Used by /fork to open a sub-thread anchored at the user's message: the
  reply (with ``reply_in_thread=True``) starts/joins a thread, and Lark
  returns the thread's id in the response. That ``thread_id`` is the routing
  key for subsequent messages in the fork (every message in the thread
  carries it). Raises if Lark rejects the reply.
  """
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload: JsonObject = {
    "msg_type": "interactive",
    "content": json.dumps(card),
    "reply_in_thread": True,
  }
  data = _request(url, token, payload)
  if data.get("code") == 0:
    d = data["data"]
    return d["message_id"], d.get("thread_id", "")
  raise RuntimeError(f"Failed to reply card in thread: {data}")


# ---------------------------------------------------------------------------
# Chat tabs
# ---------------------------------------------------------------------------

def create_chat_tab(token: str, chat_id: str, name: str, url: str) -> str:
  """Create a URL tab in chat. Returns tab_id."""
  api_url = f"{BASE_URL}/im/v1/chats/{chat_id}/chat_tabs"
  payload = {
    "chat_tabs": [{
      "tab_type": "url",
      "tab_name": name,
      "tab_content": {"url": url},
    }],
  }
  data = _request(api_url, token, payload)
  if data.get("code") == 0:
    tabs = data.get("data", {}).get("chat_tabs", [])
    if tabs:
      return tabs[0]["tab_id"]
  raise RuntimeError(f"Failed to create chat tab: {data}")


def delete_chat_tab(token: str, chat_id: str, tab_ids: list[str]) -> None:
  """Delete chat tabs."""
  api_url = f"{BASE_URL}/im/v1/chats/{chat_id}/chat_tabs/delete_tabs"
  data = _request(api_url, token, {"tab_ids": tab_ids})
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to delete chat tabs: {data}")


def update_chat_tab(token: str, chat_id: str, tab_id: str,
                    name: str, url: str) -> None:
  """Update an existing chat tab."""
  api_url = f"{BASE_URL}/im/v1/chats/{chat_id}/chat_tabs/update_tabs"
  payload = {
    "chat_tabs": [{
      "tab_id": tab_id,
      "tab_name": name,
      "tab_type": "url",
      "tab_content": {"url": url},
    }],
  }
  data = _request(api_url, token, payload)
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to update chat tab: {data}")


def list_chat_tabs(token: str, chat_id: str) -> list[JsonObject]:
  """List all tabs in chat."""
  api_url = f"{BASE_URL}/im/v1/chats/{chat_id}/chat_tabs/list_tabs"
  data = _request(api_url, token)
  if data.get("code") == 0:
    return data.get("data", {}).get("chat_tabs", [])
  raise RuntimeError(f"Failed to list chat tabs: {data}")


def sort_chat_tabs(token: str, chat_id: str, tab_ids: list[str]) -> None:
  """Sort chat tabs in the given order."""
  api_url = f"{BASE_URL}/im/v1/chats/{chat_id}/chat_tabs/sort_tabs"
  data = _request(api_url, token, {"tab_ids": tab_ids})
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to sort chat tabs: {data}")


# ---------------------------------------------------------------------------
# Create/dissolve chat
# ---------------------------------------------------------------------------

def create_chat(token: str, name: str, description: str = "") -> str:
  """Create a new group chat. Returns chat_id.

  Bot is automatically a member as the creator.
  Add users separately via add_chat_members.
  """
  url = f"{BASE_URL}/im/v1/chats"
  payload: JsonObject = {
    "name": name,
    "chat_mode": "group",
  }
  if description:
    payload["description"] = description
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["chat_id"]
  raise RuntimeError(f"Failed to create chat: {data}")


def dissolve_chat(token: str, chat_id: str) -> None:
  """Dissolve/delete a group chat."""
  url = f"{BASE_URL}/im/v1/chats/{chat_id}"
  data = _request(url, token, method="DELETE")
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to dissolve chat: {data}")


def add_chat_members(token: str, chat_id: str, user_ids: list[str]) -> None:
  """Add members to a chat."""
  url = f"{BASE_URL}/im/v1/chats/{chat_id}/members?member_id_type=open_id"
  data = _request(url, token, {"id_list": user_ids})
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to add chat members: {data}")



def remove_chat_members(
  token: str,
  chat_id: str,
  member_ids: list[str],
  *,
  member_id_type: str = "open_id",
) -> None:
  """Remove users or bots from a chat."""
  url = (
    f"{BASE_URL}/im/v1/chats/{chat_id}/members"
    f"?member_id_type={member_id_type}"
  )
  data = _request(url, token, {"id_list": member_ids}, method="DELETE")
  if data.get("code") != 0:
    raise RuntimeError(f"Failed to remove chat members: {data}")


# ---------------------------------------------------------------------------
# Sticker
# ---------------------------------------------------------------------------

def send_sticker(token: str, chat_id: str, sticker_id: str) -> str:
  """Send a sticker message. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  payload = {
    "receive_id": chat_id,
    "msg_type": "sticker",
    "content": json.dumps({"file_key": sticker_id}),
  }
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to send sticker: {data}")


def reply_sticker(token: str, message_id: str, sticker_id: str) -> str:
  """Reply with a sticker. Returns message_id."""
  url = f"{BASE_URL}/im/v1/messages/{message_id}/reply"
  payload = {
    "msg_type": "sticker",
    "content": json.dumps({"file_key": sticker_id}),
  }
  data = _request(url, token, payload)
  if data.get("code") == 0:
    return data["data"]["message_id"]
  raise RuntimeError(f"Failed to reply sticker: {data}")


# ---------------------------------------------------------------------------
# CardKit — card entity endpoints (CARDKIT_PLAN.md §2.3)
#
# Business errors arrive as HTTP 4xx WITH a JSON body, so ``_request``
# returns them as a parsed dict; ``_cardkit_call`` maps the code to a typed
# exception. A non-JSON 4xx (edge/WAF 403) still surfaces as
# ``HTTPErrorWithBody`` from ``_request`` — callers classify edge vs Lark
# exactly like the im endpoints.
# ---------------------------------------------------------------------------

class CardKitError(RuntimeError):
  """A CardKit endpoint answered a non-zero business ``code``."""

  def __init__(self, code: int, msg: str) -> None:
    super().__init__(f"CardKit error {code}: {msg}")
    self.code = code
    self.msg = msg


class CardKitSequenceError(CardKitError):
  """300317 — sequence was not strictly increasing: another writer touched
  the entity or local state is corrupted. Never blindly re-increment; the
  card must degrade (whole PUT, then new card)."""


class CardKitEntityExpiredError(CardKitError):
  """200750 — the entity passed its 14-day lifetime. Degrade to a new card."""


class CardKitEntityAbsentError(CardKitError):
  """200740 — the card entity does not exist."""


class CardKitUuidConflictError(CardKitError):
  """200770 — an operation with this uuid already applied. On a RETRY this
  means the first attempt actually succeeded: an idempotent no-op, not a
  failure."""


class CardKitAuthError(CardKitError):
  """99991663 / 99991668 — the tenant token expired mid-flight.

  Lark answers auth failures as an HTTP 4xx with a JSON ``code`` (not an
  HTTP 401), so this must be classified here or the transport would treat
  it as an entity-level business error. Auth is checked BEFORE any write,
  so nothing was applied and the entity is healthy: refresh the token and
  retry — degrading would replace a good card over a credential blip.
  """


class CardKitStreamingOffError(CardKitError):
  """300309 — ``update_element_content`` without ``streaming_mode`` ON.

  An op-level precondition, not entity state: nothing was written and the
  entity is valid. Stage B gives up on this card's animation and lets the
  Done PUT render it normally instead of replacing the card.
  """


class CardKitServerError(CardKitError):
  """300308 — "Server Internal Error": the server failed to execute the op.

  Nothing about the request or the entity is known to be wrong, so this is
  retryable: retrying with the SAME uuid is safe even if the first attempt
  actually applied (the server then answers 200770, handled as an idempotent
  no-op). Degrading on the first hit replaced a perfectly good card over one
  server hiccup (2026-12-13: a rollover part degraded mid-turn and stayed on
  screen as a frozen "Working…" card above the real answer).
  """


class CardKitGatewayTimeoutError(CardKitServerError):
  """2200 — the gateway timed out, so the result of the write is unknown."""


class CardKitRateLimitError(CardKitError):
  """230020 — the per-card update frequency limit was hit.

  An op-level condition, like auth: the entity is healthy and the request
  was simply refused. The patch-driven typewriter issues many updates per
  second, so this must NOT degrade the entity (degradation replaces the
  card mid-answer); the caller backs off and retries.
  """


class CardKitContentError(CardKitError):
  """200550 / 200570 — CardKit rejected the content of this write."""


def _cardkit_error(code: object, msg: str) -> CardKitError:
  if code in (99991663, 99991668):
    return CardKitAuthError(99991663, msg)
  if code == 300317:
    return CardKitSequenceError(300317, msg)
  if code == 200750:
    return CardKitEntityExpiredError(200750, msg)
  if code == 200740:
    return CardKitEntityAbsentError(200740, msg)
  if code == 200770:
    return CardKitUuidConflictError(200770, msg)
  if code == 300309:
    return CardKitStreamingOffError(300309, msg)
  if code == 230020:
    return CardKitRateLimitError(230020, msg)
  if code == 300308:
    return CardKitServerError(300308, msg)
  if code == 2200:
    return CardKitGatewayTimeoutError(2200, msg)
  if isinstance(code, int) and code in (200550, 200570):
    return CardKitContentError(code, msg)
  return CardKitError(code if isinstance(code, int) else -1, msg)


def _cardkit_call(url: str, token: str, payload: JsonObject,
                  method: str) -> JsonObject:
  """Call a CardKit endpoint; raise the typed error on a non-zero code."""
  data = _request(url, token, payload, method=method)
  code = data.get("code")
  if code == 0:
    return data
  raise _cardkit_error(code, str(data.get("msg", "")))


def cardkit_create_card(token: str, card: JsonObject) -> str:
  """Create a card ENTITY. Returns ``card_id``.

  The card must be schema 2.0 and ``update_multi`` must not be false
  (300302). Only the creating app may send the entity (300311), and only
  once.
  """
  url = f"{BASE_URL}/cardkit/v1/cards"
  payload = {"type": "card_json", "data": json.dumps(card)}
  data = _cardkit_call(url, token, payload, method="POST")
  card_id = str((data.get("data") or {}).get("card_id") or "")
  if not card_id:
    raise CardKitError(-1, f"create returned no card_id: {data}")
  return card_id


def cardkit_send_entity(token: str, chat_id: str, card_id: str) -> str:
  """Send an entity card as an interactive message. Returns ``message_id``.

  Wire shape differs from ``send_card``: the content is an entity REFERENCE
  (``{"type": "card", "data": {"card_id": …}}``), not the card JSON, so the
  230099 schema-strip fallback does not apply here.
  """
  url = f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id"
  payload = {
    "receive_id": chat_id,
    "msg_type": "interactive",
    "content": json.dumps({"type": "card", "data": {"card_id": card_id}}),
  }
  data = _request(url, token, payload)
  code = data.get("code")
  if code == 0:
    return data["data"]["message_id"]
  # A CardKit/IM business rejection, mapped to the typed error the transport
  # classifies (a rate limit is transient and retried; a malformed card is
  # definitive). A plain RuntimeError here made every JSON-bodied 429/5xx
  # look permanent, so one rate-limited send cost the turn its only card.
  raise _cardkit_error(code, str(data.get("msg", "")))


def cardkit_send_entity_in_thread(
  token: str, anchor_message_id: str, card_id: str,
) -> tuple[str, str]:
  """Send an entity card as a threaded reply. Returns (message_id, thread_id).

  Same entity-reference wire shape as ``cardkit_send_entity``, posted to the
  reply endpoint so a /fork branch's turn card lands INSIDE its sub-thread
  instead of the parent chat. ``reply_in_thread=True`` starts (or joins) the
  thread and Lark returns its id — the fork's routing key.
  """
  url = f"{BASE_URL}/im/v1/messages/{anchor_message_id}/reply"
  payload = {
    "msg_type": "interactive",
    "content": json.dumps({"type": "card", "data": {"card_id": card_id}}),
    "reply_in_thread": True,
  }
  data = _request(url, token, payload)
  code = data.get("code")
  if code == 0:
    d = data["data"]
    return d["message_id"], d.get("thread_id", "")
  raise _cardkit_error(code, str(data.get("msg", "")))


def cardkit_update_card(token: str, card_id: str, card: JsonObject, *,
                        sequence: int, uuid: str) -> None:
  """Whole-card update of an entity (PUT /cards/:card_id)."""
  url = f"{BASE_URL}/cardkit/v1/cards/{card_id}"
  payload = {
    "card": {"type": "card_json", "data": json.dumps(card)},
    "uuid": uuid,
    "sequence": sequence,
  }
  _cardkit_call(url, token, payload, method="PUT")


def cardkit_update_element_content(token: str, card_id: str, element_id: str,
                                   content: str, *, sequence: int,
                                   uuid: str) -> None:
  """Full-text update of one markdown/plain_text element.

  Requires ``streaming_mode`` ON for the entity (300309 otherwise); content
  is 1–100000 chars and the element must be plain_text/markdown (300310).
  Stage B/C only — Stage A status updates go through ``patch_element``.
  """
  url = (f"{BASE_URL}/cardkit/v1/cards/{card_id}"
         f"/elements/{element_id}/content")
  payload = {"uuid": uuid, "content": content, "sequence": sequence}
  _cardkit_call(url, token, payload, method="PUT")


def cardkit_add_elements(token: str, card_id: str, *, mode: str,
                         target: str, elements: list[JsonObject],
                         sequence: int, uuid: str) -> None:
  """Append (or insert_before/insert_after) elements into a container.

  ``elements`` is serialized as a JSON string per the API. An ``append``
  target must be a container component (e.g. collapsible_panel); an empty
  ``target`` appends to the end of the body.
  """
  url = f"{BASE_URL}/cardkit/v1/cards/{card_id}/elements"
  payload: JsonObject = {
    "type": mode,
    "uuid": uuid,
    "sequence": sequence,
    "elements": json.dumps(elements),
  }
  if target:
    payload["target_element_id"] = target
  _cardkit_call(url, token, payload, method="POST")


def cardkit_patch_element(token: str, card_id: str, element_id: str,
                          patch: JsonObject, *, sequence: int,
                          uuid: str) -> None:
  """Update one element's attributes (PATCH /elements/:element_id).

  The attributes go in ``partial_element`` as a JSON-SERIALIZED STRING
  (spreading them at the top level fails with 99992402 field validation,
  verified 2026-12-11). ``tag`` cannot change (300312). This endpoint does
  NOT require streaming_mode — its error table has no 300309, which is why
  Stage A status updates use it instead of ``update_element_content``.
  """
  url = f"{BASE_URL}/cardkit/v1/cards/{card_id}/elements/{element_id}"
  payload: JsonObject = {
    "partial_element": json.dumps(patch),
    "uuid": uuid,
    "sequence": sequence,
  }
  _cardkit_call(url, token, payload, method="PATCH")


def cardkit_set_settings(token: str, card_id: str, settings: JsonObject, *,
                         sequence: int, uuid: str) -> None:
  """Update entity settings (e.g. ``{"config": {"streaming_mode": …}}``)."""
  url = f"{BASE_URL}/cardkit/v1/cards/{card_id}/settings"
  payload = {
    "settings": json.dumps(settings),
    "uuid": uuid,
    "sequence": sequence,
  }
  _cardkit_call(url, token, payload, method="PATCH")
