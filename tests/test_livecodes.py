import json
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from nemo.lark import livecodes


REFERENCE = 'visualize{"path":"demo.html","title":"Demo"}'


def test_share_only_above_applink_limit(tmp_path, monkeypatch):
  html = "<p>你好 🌍</p>"
  (tmp_path / "demo.html").write_text(html)
  with patch.object(livecodes, "urlopen", return_value=BytesIO(b"abc12345678")) as upload:
    inline = livecodes.prepare_answer(REFERENCE, str(tmp_path))[0]
    assert isinstance(inline, livecodes.Preview)
    monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", len(inline.app_link))
    assert livecodes.prepare_answer(REFERENCE, str(tmp_path))[0] == inline
    upload.assert_not_called()

    monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", len(inline.app_link) - 1)
    first, _, second, _ = livecodes.prepare_answer(REFERENCE + "\n" + REFERENCE, str(tmp_path))
    assert first == second
    assert isinstance(first, livecodes.Preview)
    upload.assert_called_once()
    request = upload.call_args.args[0]
    assert request.full_url == "https://api2.livecodes.io/share"
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {
      "title": "Demo", "mode": "result",
      "markup": {"language": "html", "content": livecodes._BASE_STYLES + html},
    }
    assert parse_qs(urlsplit(first.app_link).query)["url"] == [first.browser_url]
    assert parse_qs(urlsplit(first.browser_url).query) == {
      "x": ["id/abc12345678"], "mode": ["result"], "loading": ["eager"],
    }


@pytest.mark.parametrize("response", [TimeoutError(), b"", b"bad&id=oops"])
def test_unavailable_share_keeps_prose(tmp_path, monkeypatch, response):
  (tmp_path / "demo.html").write_text("<p>Test</p>")
  monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", 300)
  with patch.object(livecodes, "urlopen", side_effect=[response if isinstance(response, Exception)
                                                      else BytesIO(response)]) as upload:
    result = livecodes.prepare_answer("Intro\n" + REFERENCE, str(tmp_path))
    upload.assert_called_once()
    assert "".join(result).startswith("Intro\nInteractive preview unavailable")


def test_control_without_share_oversized_preview_is_unavailable(tmp_path, monkeypatch):
  (tmp_path / "demo.html").write_text("<p>Test</p>")
  monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", 300)
  with patch.object(livecodes, "_share_project",
                    side_effect=livecodes._PreviewUnavailable("LiveCodes link is too long")):
    result = livecodes.prepare_answer(REFERENCE, str(tmp_path))
    assert "link is too long" in "".join(result)


def _duplicate_parts(tmp_path, monkeypatch):
  monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", 300)
  for name in ("demo.html", "copy.html"):
    (tmp_path / name).write_text("<p>Test</p>")
  return [REFERENCE, REFERENCE.replace("demo.html", "copy.html")]


def test_duplicate_project_shared_once_per_turn(tmp_path, monkeypatch):
  parts = _duplicate_parts(tmp_path, monkeypatch)
  with patch.object(livecodes, "_share_project", side_effect=["a"*11, "b"*11]) as share:
    first, second = livecodes.prepare_parts(parts, str(tmp_path))
    assert first == second
    share.assert_called_once()
    assert livecodes.prepare_parts(parts, str(tmp_path))[0] != first
    assert share.call_count == 2


def test_control_per_part_cache_uploads_twice(tmp_path, monkeypatch):
  parts = _duplicate_parts(tmp_path, monkeypatch)
  prepare = livecodes.prepare_answer
  with patch.object(livecodes, "prepare_answer", lambda text, cwd, _: prepare(text, cwd)), \
       patch.object(livecodes, "_share_project", side_effect=["a"*11, "b"*11]) as share:
    first, second = livecodes.prepare_parts(parts, str(tmp_path))
    assert first != second
    assert share.call_count == 2


def test_timeout_not_retried_across_parts(tmp_path, monkeypatch):
  parts = _duplicate_parts(tmp_path, monkeypatch)
  with patch.object(livecodes, "urlopen", side_effect=TimeoutError) as upload:
    first, second = livecodes.prepare_parts(parts, str(tmp_path))
    upload.assert_called_once()
    assert "timed out" in first[0] and "demo.html" in first[0]
    assert "copy.html" in second[0]


class _TrackedInput(str):
  consumed = 0

  def __getitem__(self, index):
    self.consumed += 1
    return super().__getitem__(index)


def test_compression_stops_before_reading_large_tail():
  project = _TrackedInput("".join(map(str, range(50000))))
  assert livecodes._inline_links(project) is None
  assert 0 < project.consumed < len(project) // 2


def test_control_unbounded_compression_reads_entire_project(monkeypatch):
  monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", 10_000_000)
  project = _TrackedInput("".join(map(str, range(50000))))
  assert livecodes._inline_links(project) is not None
  assert project.consumed >= len(project)


def test_repetitive_project_keeps_original_inline_url():
  project = "a" * 150_000
  encoded = livecodes.lzstring.LZString.compressToEncodedURIComponent(project)
  assert livecodes._inline_links(project) == livecodes._preview_links(f"code/{encoded}")


def test_http_failure_reports_status_and_relative_path(tmp_path, monkeypatch):
  from urllib.error import HTTPError

  monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", 300)
  (tmp_path / "out").mkdir()
  (tmp_path / "out/demo.html").write_text("test")
  error = HTTPError(livecodes._SHARE_ENDPOINT, 413, "too large", {}, BytesIO())
  with patch.object(livecodes, "urlopen", side_effect=error):
    result = livecodes.prepare_answer(REFERENCE.replace("demo.html", "out/demo.html"), str(tmp_path))
  assert "HTTP 413" in result[0]
  assert "`out/demo.html`" in result[0]
  assert str(tmp_path) not in result[0]


def test_duplicate_project_delivers_one_card(tmp_path, monkeypatch):
  import asyncio
  from nemo.lark_channel import LarkChannel

  parts = _duplicate_parts(tmp_path, monkeypatch)
  channel = LarkChannel("oc_test")
  with patch.object(livecodes, "_share_project", side_effect=["a"*11, "b"*11]) as share, \
       patch.object(channel, "_retry_on_auth_error", return_value="om_card") as send:
    asyncio.run(channel.deliver_reply_artifacts(channel.chat_id, parts, working_dir=str(tmp_path)))
    share.assert_called_once()
    send.assert_called_once()
