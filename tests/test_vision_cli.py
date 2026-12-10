"""Tests for nemo.vision_cli content-block selection and response parsing."""

import http.client
import io
import json
import os
import time
import urllib.error
import urllib.request
from unittest import mock

import pytest

from nemo import http_retry, vision_cli
from nemo.agent_factory import MediaVision, model_media_vision
from nemo.presets import Preset
from nemo.vision_cli import (
  _DEFAULT_BASE_URL, _DEFAULT_MODEL, _media_block, _extract_content,
  describe, helper_available, load_config, standing_hint,
)


def _write_cfg(tmp_path, obj) -> str:
  p = tmp_path / "vision.json"
  p.write_text(json.dumps(obj))
  return str(p)


def test_load_config_reads_all_fields(tmp_path):
  cfg = _write_cfg(tmp_path, {
    "baseURL": "https://x/v1/", "apiKey": "sk-literal", "model": "m1"})
  base, key, model = load_config(cfg)
  assert base == "https://x/v1"   # trailing slash trimmed
  assert key == "sk-literal"
  assert model == "m1"


def test_load_config_apikey_env_ref(tmp_path):
  cfg = _write_cfg(tmp_path, {"apiKey": "{env:MY_VISION_KEY}"})
  with mock.patch.dict(os.environ, {"MY_VISION_KEY": "sk-env"}, clear=False):
    base, key, model = load_config(cfg)
  assert key == "sk-env"
  assert (base, model) == (_DEFAULT_BASE_URL, _DEFAULT_MODEL)  # defaults fill gaps


def test_load_config_absent_apikey_falls_back_to_bailian_env(tmp_path):
  cfg = _write_cfg(tmp_path, {"model": "m2"})  # no apiKey field
  with mock.patch.dict(os.environ, {"BAILIAN_API_KEY": "sk-bailian"}, clear=False):
    _, key, model = load_config(cfg)
  assert key == "sk-bailian"
  assert model == "m2"


def test_load_config_missing_file_uses_defaults(tmp_path):
  with mock.patch.dict(os.environ, {"BAILIAN_API_KEY": "sk-b"}, clear=False):
    base, key, model = load_config(str(tmp_path / "nope.json"))
  assert (base, model) == (_DEFAULT_BASE_URL, _DEFAULT_MODEL)
  assert key == "sk-b"


def test_helper_available_true_when_key_resolves(tmp_path):
  cfg = _write_cfg(tmp_path, {"apiKey": "sk-literal"})
  assert helper_available(cfg) is True


def test_helper_unavailable_when_no_file_and_no_env(tmp_path):
  missing = str(tmp_path / "nope.json")
  with mock.patch.dict(os.environ, {}, clear=True):  # no BAILIAN_API_KEY
    assert helper_available(missing) is False


def test_helper_unavailable_when_env_ref_unset(tmp_path):
  cfg = _write_cfg(tmp_path, {"apiKey": "{env:UNSET_VISION_KEY}"})
  with mock.patch.dict(os.environ, {}, clear=True):
    assert helper_available(cfg) is False


def test_media_vision_builtin_model_sees_image_not_video():
  # A non-preset is the agent's own built-in model (Claude/Codex): sees images
  # natively, never video. Patch resolve_preset + load_presets so the result is
  # independent of any ambient ~/.nemo/models.json.
  with mock.patch("nemo.presets.resolve_preset", return_value=None), \
       mock.patch("nemo.presets.load_presets", return_value={}):
    assert model_media_vision("claude", "claude-opus-4-7") == MediaVision(True, False)
    assert model_media_vision("codex", "gpt-5.5") == MediaVision(True, False)


def test_media_vision_resolves_preset_by_remote_id():
  # After a preset /model switch the live model is the resolved remote id
  # (e.g. deepseek-v4-pro[1m]), not the preset name. Capability must still
  # resolve — else a text-only preset reads as a vision model and loses its
  # nemo-vision hint.
  ds = Preset(name="deepseek-v4-pro", anthropic_url="https://x",
              anthropic_remote="deepseek-v4-pro[1m]")  # sees_* default False
  with mock.patch("nemo.presets.resolve_preset", return_value=None), \
       mock.patch("nemo.presets.load_presets",
                  return_value={"deepseek-v4-pro": ds}):
    assert model_media_vision("claude", "deepseek-v4-pro[1m]") == MediaVision(False, False)


def test_media_vision_preset_uses_declared_flags():
  vl = Preset(name="qwen-vl", openai_url="https://x", sees_image=True, sees_video=True)
  with mock.patch("nemo.presets.resolve_preset", return_value=vl):
    assert model_media_vision("codex", "qwen-vl") == MediaVision(True, True)


def test_media_vision_text_preset_is_routed_to_nemo_vision():
  # deepseek/kimi: a preset with no vision block defaults to text-only.
  text = Preset(name="deepseek-v4-pro", anthropic_url="https://x")
  with mock.patch("nemo.presets.resolve_preset", return_value=text):
    assert model_media_vision("claude", "deepseek-v4-pro") == MediaVision(False, False)


def _write(tmp_path, name: str) -> str:
  p = tmp_path / name
  p.write_bytes(b"\x00\x01\x02\x03")
  return str(p)


def test_media_block_video(tmp_path):
  block = _media_block(_write(tmp_path, "clip.mp4"))
  assert block["type"] == "video_url"
  url = block["video_url"]["url"]
  assert isinstance(url, str) and url.startswith("data:video/mp4;base64,")


def test_media_block_image(tmp_path):
  block = _media_block(_write(tmp_path, "shot.png"))
  assert block["type"] == "image_url"
  url = block["image_url"]["url"]
  assert isinstance(url, str) and url.startswith("data:image/png;base64,")


def test_media_block_image_jpg(tmp_path):
  block = _media_block(_write(tmp_path, "a.JPG"))  # case-insensitive ext
  assert block["type"] == "image_url"
  assert block["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_media_block_unsupported_ext(tmp_path):
  with pytest.raises(SystemExit):
    _media_block(_write(tmp_path, "notes.txt"))


def test_extract_content_ok():
  body = {"choices": [{"message": {"content": "  a person typing  "}}]}
  assert _extract_content(body) == "a person typing"


@pytest.mark.parametrize("body", [
  {},                                   # no choices
  {"choices": []},                      # empty choices
  {"choices": [{"message": {}}]},       # no content
  {"choices": [{"message": {"content": "  "}}]},  # blank content
  "not a dict",                          # wrong top-level type
])
def test_extract_content_malformed(body):
  with pytest.raises(SystemExit):
    _extract_content(body)


# ---------------------------------------------------------------------------
# standing_hint — the system-prompt nemo-vision note for text-only models
# ---------------------------------------------------------------------------

def test_standing_hint_textonly_with_helper():
  """Text-only model + helper configured → a note pointing at nemo-vision and
  away from the Read tool."""
  with mock.patch("nemo.vision_cli.helper_available", return_value=True):
    note = standing_hint(model_sees_images=False)
  assert "nemo-vision" in note
  assert "Read tool" in note


def test_standing_hint_forbids_guessing_when_helper_fails():
  """Anti-hallucination guard: the note must tell the model to admit it can't
  see the file rather than fabricate a description if nemo-vision fails/missing
  (the deepseek daemon hit exactly this — nemo-vision off PATH → it guessed)."""
  with mock.patch("nemo.vision_cli.helper_available", return_value=True):
    note = standing_hint(model_sees_images=False)
  assert "NEVER guess" in note
  assert "cannot see" in note


def test_standing_hint_vision_model_empty():
  """A model that sees images natively needs no note, even with a helper."""
  with mock.patch("nemo.vision_cli.helper_available", return_value=True):
    assert standing_hint(model_sees_images=True) == ""


def test_standing_hint_no_helper_empty():
  """No vision helper configured → no note (don't advertise a dead tool)."""
  with mock.patch("nemo.vision_cli.helper_available", return_value=False):
    assert standing_hint(model_sees_images=False) == ""


# ---------------------------------------------------------------------------
# transport — the endpoint call is the one most likely to be cut, because the
# body is a base64 image/video (megabytes) and the upload stays open long
# enough for the egress path to drop it. Before http_retry this was a bare
# urlopen whose IncompleteRead escaped as a traceback.
# ---------------------------------------------------------------------------

_VISION_BODY = json.dumps({"choices": [{"message": {"content": "a person typing"}}]})


class _VisionResponse:
  def __init__(self, body: bytes) -> None:
    self._body = body

  def read(self) -> bytes:
    return self._body

  def __enter__(self) -> _VisionResponse:
    return self

  def __exit__(self, *exc: object) -> bool:
    return False


def _describe_setup(monkeypatch, outcomes: list[object]) -> list[object]:
  """Hermetic ``describe()``: fake config, fake endpoint, scripted outcomes."""
  monkeypatch.setattr(
    vision_cli, "load_config",
    lambda *args, **kwargs: ("https://x.test/v1", "sk-test", "m1"))
  monkeypatch.setattr(time, "sleep", lambda _s: None)
  calls: list[object] = []

  def fake_urlopen(req: object, timeout: object = None) -> object:
    calls.append(req)
    outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
    if isinstance(outcome, BaseException):
      raise outcome
    return outcome

  monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
  return calls


def test_a_cut_response_is_retried_and_the_description_survives(monkeypatch, tmp_path):
  calls = _describe_setup(monkeypatch, [
    http.client.IncompleteRead(b"x" * 801, 14940),
    _VisionResponse(_VISION_BODY.encode()),
  ])
  shot = _write(tmp_path, "shot.png")
  assert describe(shot, "what is this?") == "a person typing"
  assert len(calls) == 2


def test_control_without_the_retry_the_cut_takes_the_description_with_it(
    monkeypatch, tmp_path):
  """Patch the retry budget out: the same cut must fail the call again."""
  monkeypatch.setattr(http_retry, "RETRY_ATTEMPTS", 1)
  calls = _describe_setup(
    monkeypatch, [http.client.IncompleteRead(b"x" * 801, 14940)])
  with pytest.raises(SystemExit, match="连接被中断"):
    describe(_write(tmp_path, "shot.png"), "what is this?")
  assert len(calls) == 1


def test_a_cut_upload_is_retried(monkeypatch, tmp_path):
  """The reset can land while sending, wrapped by urllib."""
  calls = _describe_setup(monkeypatch, [
    urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
    _VisionResponse(_VISION_BODY.encode()),
  ])
  assert describe(_write(tmp_path, "shot.png"), "q") == "a person typing"
  assert len(calls) == 2


def test_an_http_error_exits_readably_and_is_not_retried(monkeypatch, tmp_path):
  calls = _describe_setup(monkeypatch, [urllib.error.HTTPError(
    "https://x.test/v1/chat/completions", 401, "Unauthorized", {},
    io.BytesIO(b'{"error":{"message":"invalid key"}}'))])
  with pytest.raises(SystemExit) as caught:
    describe(_write(tmp_path, "shot.png"), "q")
  assert "HTTP 401" in str(caught.value)
  assert "invalid key" in str(caught.value)
  assert len(calls) == 1


def test_a_non_json_body_exits_instead_of_tracing_back(monkeypatch, tmp_path):
  _describe_setup(monkeypatch, [_VisionResponse(b"<html>502</html>")])
  with pytest.raises(SystemExit, match="不是合法 JSON"):
    describe(_write(tmp_path, "shot.png"), "q")
