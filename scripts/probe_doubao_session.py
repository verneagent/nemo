"""Check one known test conversation without sending a prompt or creating a session.

Run as python -m scripts.probe_doubao_session CID. Never print history or IDs.
"""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile

from nemo.doubao_agent import _AcpConnection, _AcpError, _environment, doubao_executable
from nemo.doubao_desktop import conversation_id
from nemo.doubao_transcript import export_history


def mapped_session(cid: str, root: Path) -> str | None:
  key = f"acp:conversation:{cid}"
  candidates = []
  for path in root.glob("*/db_storage.json"):
    values = json.loads(path.read_bytes())["values"]
    if key in values:
      candidates.append(json.loads(values[key]))
  if not candidates:
    return None
  if len(candidates) != 1:
    raise RuntimeError("Ambiguous reverse session mapping")
  session = candidates[0]
  if not isinstance(session, str) or not session or session.isdecimal() or conversation_id(session) != cid:
    raise RuntimeError("Unverified reverse session mapping")
  return session


async def check(cid: str) -> None:
  if not cid.isascii() or not cid.isdecimal() or cid.startswith("0"):
    raise ValueError("Expected a positive numeric test conversation ID")
  before = export_history(cid)
  if not before:
    raise RuntimeError("No test history available")
  root = Path.home() / "Library/Application Support/doubao_cli/doubao-cli-pc-login"
  session = mapped_session(cid, root)
  print("ACP mapping:", bool(session))
  with tempfile.TemporaryDirectory() as cwd:
    process = await asyncio.create_subprocess_exec(
      doubao_executable(), "acp", "serve", cwd=cwd, env=_environment(), start_new_session=True,
      stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
    )
    client = _AcpConnection(process)
    try:
      hello = await client.request("initialize", {
        "protocolVersion": 1, "clientInfo": {"name": "nemo", "version": "1.0.0"},
        "clientCapabilities": {},
      }, timeout=12)
      if hello.get("protocolVersion") != 1 or not hello["agentCapabilities"].get("loadSession"):
        raise RuntimeError("Session load not advertised")
      for label, key in [("numeric", cid), ("mapped", session)]:
        if not key:
          continue
        try:
          await client.request("session/load", {
            "sessionId": key, "cwd": cwd, "mcpServers": [],
          }, timeout=12)
        except _AcpError as exc:
          print(label, "load error:", exc.code)
          if exc.code != -32002:
            raise RuntimeError("Unexpected ACP failure") from None
        else:
          print(label, "load accepted")
    finally:
      await client.close()
  if export_history(cid) != before:
    raise RuntimeError("Cannot verify unchanged history")
  print("Exported history unchanged")


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("cid")
  asyncio.run(check(parser.parse_args().cid))
