import json
from unittest.mock import AsyncMock, Mock

import pytest

from scripts import probe_doubao_session as probe


def test_ambiguous_reverse_mapping(tmp_path):
  for name in ("a", "b"):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "db_storage.json").write_text(json.dumps({
      "values": {"acp:conversation:123": json.dumps(name)}
    }))
  with pytest.raises(RuntimeError, match="Ambiguous"):
    probe.mapped_session("123", tmp_path)


@pytest.mark.parametrize("mapped", [None, "test-uuid"])
def test_session_probe_only_loads_known_ids(mapped, monkeypatch, capsys):
  client = Mock()
  client.request = AsyncMock(side_effect=[
    {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}},
    probe._AcpError("session/load", {"code": -32002}), {},
  ])
  client.close = AsyncMock()
  monkeypatch.setattr(probe, "_AcpConnection", lambda p: client)
  monkeypatch.setattr(probe, "doubao_executable", lambda: "doubao")
  monkeypatch.setattr(probe, "export_history", lambda cid: [("private", "reply")])
  monkeypatch.setattr(probe, "mapped_session", lambda cid, root: mapped)
  monkeypatch.setattr(probe.asyncio, "create_subprocess_exec", AsyncMock())
  probe.asyncio.run(probe.check("12345"))
  calls = [call.args for call in client.request.await_args_list]
  expected = ["12345", mapped] if mapped else ["12345"]
  assert [method for method, _ in calls] == ["initialize"] + ["session/load"] * len(expected)
  assert [params["sessionId"] for _, params in calls[1:]] == expected
  client.close.assert_awaited_once()
  output = capsys.readouterr().out
  assert "-32002" in output
  assert not any(value in output for value in ["private", "reply", "12345", "test-uuid"])
