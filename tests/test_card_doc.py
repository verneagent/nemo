"""Tests for nemo.lark.card_doc — cards materialised as readable files."""

import json
from unittest import mock

import pytest

from nemo.lark import card_doc
from nemo.lark.interactive import extract_card_blocks, extract_interactive_text


def _item(card: dict, mid: str = "om_test") -> dict:
  return {
    "message_id": mid,
    "msg_type": "interactive",
    "body": {"content": json.dumps(card, ensure_ascii=False)},
  }


def _schema2(elements: list[dict], title: str = "Done ✓") -> dict:
  return {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": title}},
    "body": {"elements": elements},
  }


@pytest.fixture()
def root(tmp_path, monkeypatch):
  monkeypatch.setattr(card_doc, "artifact_root", lambda: str(tmp_path))
  return tmp_path


def test_blocks_join_to_the_flat_extraction():
  """The block walker and the inline renderer must not drift."""
  content = _schema2([
    {"tag": "markdown", "content": "first"},
    {"tag": "hr"},
    {"tag": "collapsible_panel", "header": {
      "title": {"tag": "plain_text", "content": "more"}},
     "elements": [{"tag": "markdown", "content": "inside"}]},
  ])
  flat = extract_interactive_text(content)
  body = flat.split("\n", 1)[1]
  assert "\n".join(b.text for b in extract_card_blocks(content)) == body


def test_simplified_rows_are_blocks():
  content = {
    "title": "T",
    "elements": [
      [{"tag": "text", "text": "a"}],
      [{"tag": "text", "text": "b"}],
    ],
  }
  blocks = extract_card_blocks(content)
  assert [b.tag for b in blocks] == ["row", "row"]
  assert [b.text for b in blocks] == ["a", "b"]


def test_a_small_card_is_inlined_without_writing_files(root):
  ref = card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": "hi"}])),
    chat_id="oc_1", message_id="om_small")
  assert ref == "Done ✓\nhi"
  assert not list(root.iterdir())


def test_a_large_card_becomes_a_file_reference(root):
  tail = "TAIL-MARKER-9f3"
  body = "x" * 1200 + tail
  ref = card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": body}]), "om_big"),
    chat_id="oc_1", message_id="om_big")
  assert "Full card text:" in ref
  assert "Original card JSON:" in ref
  # The prompt carries a preview, not the whole body.
  assert tail not in ref
  md = root / "oc_1" / "om_big.md"
  js = root / "oc_1" / "om_big.json"
  assert tail in md.read_text(encoding="utf-8")
  assert json.loads(js.read_text(encoding="utf-8"))["schema"] == "2.0"


def test_a_changed_card_refreshes_its_file(root):
  """Card messages are editable (PATCH), so a cached file must not go stale."""
  mid = "om_edit"
  first = _item(_schema2([{"tag": "markdown", "content": "A" * 1200}]), mid)
  card_doc.card_reference(first, chat_id="oc_1", message_id=mid)
  second = _item(_schema2([{"tag": "markdown", "content": "B" * 1200}]), mid)
  card_doc.card_reference(second, chat_id="oc_1", message_id=mid)
  text = (root / "oc_1" / f"{mid}.md").read_text(encoding="utf-8")
  assert "B" * 50 in text
  assert "A" * 50 not in text


def _boom(*_args, **_kwargs):
  raise OSError("disk full")


def test_a_write_failure_inlines_instead_of_dropping_content(
    root, monkeypatch, caplog):
  monkeypatch.setattr(card_doc, "_write_atomic", _boom)
  body = "y" * 1200
  ref = card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": body}]), "om_fail"),
    chat_id="oc_1", message_id="om_fail")
  assert body in ref
  assert "write failed" in caplog.text


def test_an_oversized_failed_card_is_truncated_explicitly(root, monkeypatch):
  monkeypatch.setattr(card_doc, "_write_atomic", _boom)
  body = "Z" * (card_doc.CARD_FALLBACK_INLINE_CHARS + 500) + "END-MARKER"
  ref = card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": body}]), "om_huge"),
    chat_id="oc_1", message_id="om_huge")
  assert "END-MARKER" not in ref
  assert "could not be written to disk" in ref


def test_a_hostile_message_id_cannot_escape_the_artifact_root(root):
  item = _item(_schema2([{"tag": "markdown", "content": "x" * 1200}]),
               "../../etc/passwd")
  card_doc.card_reference(
    item, chat_id="../outside", message_id="../../etc/passwd")
  import os
  root_real = os.path.realpath(str(root))
  for path in root.rglob("*"):
    assert os.path.realpath(str(path)).startswith(root_real + os.sep)


def test_control_without_the_size_policy_a_large_card_is_inlined(root, monkeypatch):
  """Permanent control: the file reference is decided by the size policy.

  With the threshold patched out (i.e. the pre-feature "inline everything"
  behaviour) a large card's whole body lands in the prompt and nothing is
  written — which is exactly what the tests above must fail to see.
  """
  monkeypatch.setattr(card_doc, "CARD_INLINE_CHARS", 1_000_000)
  body = "x" * 1200 + "TAIL-MARKER-9f3"
  ref = card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": body}]), "om_big"),
    chat_id="oc_1", message_id="om_big")
  assert "TAIL-MARKER-9f3" in ref
  assert "Full card text:" not in ref
  assert not list(root.iterdir())


def test_a_dotdot_chat_id_cannot_escape_the_artifact_root(root):
  """`.`/`..` survive the filename character class but are still traversal."""
  card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": "x" * 1200}])),
    chat_id="..", message_id="..")
  import os
  root_real = os.path.realpath(str(root))
  assert [p.name for p in root.iterdir()] == ["unknown"]
  for path in root.rglob("*"):
    assert os.path.realpath(str(path)).startswith(root_real + os.sep)


def test_text_reference_materialises_a_relay_card_body(root):
  """The relay hands over text, not JSON — a big body still becomes a file."""
  tail = "TAIL-RELAY-5b2"
  ref = card_doc.text_reference(
    "x" * 1200 + tail, chat_id="oc_1", message_id="om_relay")
  assert "Full card text:" in ref
  assert "Original card JSON:" not in ref
  assert tail not in ref
  md = root / "oc_1" / "om_relay.md"
  assert tail in md.read_text(encoding="utf-8")
  assert not (root / "oc_1" / "om_relay.json").exists()


def test_a_lone_surrogate_still_falls_back_to_inlined_text(root):
  """UnicodeEncodeError is a ValueError, not an OSError: it must not escape."""
  body = "y" * 1200 + "\ud800"
  ref = card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": body}])),
    chat_id="oc_1", message_id="om_surrogate")
  assert "y" * 1200 in ref
  assert not list((root / "oc_1").glob("*.tmp"))


def test_an_unchanged_card_is_not_rewritten(root, monkeypatch):
  card = _item(_schema2([{"tag": "markdown", "content": "x" * 1200}]), "om_same")
  with mock.patch.object(card_doc, "_write_atomic",
                         wraps=card_doc._write_atomic) as write:
    card_doc.card_reference(card, chat_id="oc_1", message_id="om_same")
    assert write.call_count == 2
    card_doc.card_reference(card, chat_id="oc_1", message_id="om_same")
    assert write.call_count == 2


def test_old_card_artifacts_are_pruned(root, monkeypatch):
  import os
  monkeypatch.setattr(card_doc, "CARD_MAX_CARDS_PER_CHAT", 2)
  for index, stamp in enumerate((1000.0, 2000.0, 3000.0)):
    mid = f"om_old{index}"
    card_doc.card_reference(
      _item(_schema2([{"tag": "markdown", "content": "x" * 1200}]), mid),
      chat_id="oc_1", message_id=mid)
    os.utime(root / "oc_1" / f"{mid}.md", (stamp, stamp))
  card_doc.card_reference(
    _item(_schema2([{"tag": "markdown", "content": "x" * 1200}]), "om_new"),
    chat_id="oc_1", message_id="om_new")
  names = sorted(p.name for p in (root / "oc_1").iterdir())
  assert "om_old0.md" not in names and "om_old0.json" not in names
  assert "om_new.md" in names


def test_a_template_card_still_yields_a_reference(root):
  ref = card_doc.card_reference(
    _item({"type": "template", "data": {"template_id": "tpl"}}),
    chat_id="oc_1", message_id="om_tpl")
  assert ref == "[interactive]"
