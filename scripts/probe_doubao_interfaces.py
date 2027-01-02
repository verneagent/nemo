"""Check advertised interfaces only. No prompts, sessions, or audio uploads."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import tempfile
from urllib.request import urlopen

INDEX = "https://open.doubao.com/llms-docs/zh-CN/llms-7690417548168498389.txt"
TERMS = re.compile(
  r"语音|音频|通话|录音|麦克风|audio|omniav|voice|webrtc|\bpcm\b|\brtc\b|microphone|realtime|实时对话|双工|语聊",
  re.I,
)


def read_doc(url):
  with urlopen(url, timeout=12) as response:
    page = response.read().decode()
  if len(page) < 200 or "<html" in page[:500].lower():
    raise ValueError(f"Unexpected document format: {url}")
  return page


def scan_doc(url):
  return sorted(set(word.lower() for word in TERMS.findall(read_doc(url))))


def check_docs(all_docs=False):
  indexes = [INDEX]
  if all_docs:
    indexes = re.findall(r"\]\((https://open\.doubao\.com/llms-docs/[^)]+\.txt)\)",
                         read_doc("https://open.doubao.com/llms.txt"))
    if not indexes:
      raise ValueError("No documentation indexes found")
  urls = {}
  for index in indexes:
    pages = re.findall(r"\]\((https://open\.doubao\.com/document/[^)]+\.md)\)", read_doc(index))
    if not pages:
      raise ValueError(f"No matching documents in {index}")
    urls.update(dict.fromkeys(pages))
  with ThreadPoolExecutor(3) as pool:
    for url, terms in zip(urls, pool.map(scan_doc, urls)):
      if terms:
        print(url, ", ".join(terms))
  print(f"Scanned {len(urls)} public documents. Keyword matches require manual review.")


MEDIA = re.compile(TERMS.pattern + r"|opus|全双工|omni_av|(?<![a-z])(?:mmt|pcm|rtc|voip|call)(?![a-z])", re.I)


def api_summary(page):
  """Prefer embedded API declarations, falling back to Markdown-only endpoint pages."""
  for block in re.findall(r"^```json\s*\n(.*?)^```", page, re.M | re.S):
    if '"apiSchema"' not in block:
      continue
    obj = json.loads(block)
    if not isinstance(obj, dict) or "apiSchema" not in obj:
      continue
    schema = obj["apiSchema"]
    security = schema.get("security") or {}
    offline = {s["name"] for s in security.get("scopeInfos", []) if "offline" in s.get("tags", [])}
    scopes = set(security.get("requiredScopes", [])) - offline
    media = set()

    def inspect(value):
      if isinstance(value, dict):
        for key, child in value.items():
          if key not in ("description", "example", "examples", "title"):
            inspect(key)
            inspect(child)
      elif isinstance(value, list):
        for child in value:
          inspect(child)
      elif isinstance(value, str) and MEDIA.search(value):
        media.update(hit.group().lower() for hit in MEDIA.finditer(value))

    inspect(schema["path"])
    inspect(sorted(scopes))
    inspect(schema.get("parameters"))
    inspect(schema.get("requestBody"))
    inspect(schema.get("responses"))
    return schema["path"], scopes, set(security.get("supportedAccessToken", [])), media
  # Several endpoints (including file upload) only publish a Markdown table.
  path = re.search(r"\| 请求地址 \| `https://open\.doubao\.com(/open-apis/[^`]+)`", page)
  if not path:
    return None
  auth = page.partition("## 权限要求")[2].split("\n## ", 1)[0]
  scopes = {name for name, note in re.findall(r"^- `([\w.:_-]+)`(.*)$", auth, re.M) if "offline" not in note}
  tokens = set(re.findall(r"(?:user|tenant)_access_token", page.partition("## 权限要求")[0]))
  return path[1], scopes, tokens, set(term.lower() for term in MEDIA.findall(page))


def check_scopes():
  pages = list(dict.fromkeys(re.findall(
    r"\]\((https://open\.doubao\.com/document/[^)]+\.md)\)", read_doc(INDEX))))
  if not pages:
    raise ValueError("Empty OpenAPI index")
  scopes, unparsed, hits = set(), [], 0
  with ThreadPoolExecutor(3) as pool:
    for url, page in zip(pages, pool.map(read_doc, pages)):
      result = api_summary(page)
      if result is None:
        unparsed.append(url)
        continue
      path, permissions, tokens, media = result
      print(path, sorted(tokens), sorted(permissions), "media markers:", sorted(media))
      hits += bool(media)
      scopes.update(permissions)
  for url in unparsed:
    print("No API declaration parsed:", url)
  print(f"{len(pages)} pages, {len(pages)-len(unparsed)} API declarations, "
        f"{len(scopes)} distinct required scopes excluding offline tags, {hits} media candidates")


def voice_entry_markers(bundle: bytes) -> dict[str, int]:
  """Separate shared enum and flag declarations from possible client call sites."""
  return {
    "enum_declarations": len(re.findall(rb'\.VOICE_CALL=1001\]="VOICE_CALL"', bundle)),
    "voice_flag_definitions": len(re.findall(rb'voice_chat_\w+:\{parmas:', bundle)),
    "voice_flag_reads": len(re.findall(rb'\(["\']voice_chat_\w+["\']', bundle)),
    "engine_invocations": bundle.count(b'.invoke("OmniAVEngine",'),
    "session_invocations": bundle.count(b'.invoke("OmniAVSession",'),
    "preconnect_calls": bundle.count(b'.preGetMmtAccess('),
  }


def check_runtime():
  """Compare installed macOS code only. Do not access CLI login or session files."""
  root = Path.home() / "Library/Application Support/doubao_cli/app/current"
  manifest = json.loads((root / "manifest.json").read_bytes())
  files = {item["path"] for item in manifest["files"]}
  print("CLI version", manifest["version"], "packaged files", len(files))
  for lib in ("libDoubaoMMT.dylib", "libomni_av_c.dylib"):
    print(lib, "listed:", any(Path(f).name == lib for f in files))
  entries = sorted((root / "resources/js_app").glob("entry-*/main.js"))
  if not entries:
    raise ValueError("No CLI JavaScript entries")
  for entry in entries:
    print(entry.parent.name, voice_entry_markers(entry.read_bytes()))
  desktop = Path("/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/Frameworks")
  main = desktop / "Doubao Browser Framework.framework/Versions/Current/Resources/local_webcontents/apps/entry-main/main.js"
  if main.is_file():
    print("Desktop reference", voice_entry_markers(main.read_bytes()))


def check_acp():
  request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": 1, "clientInfo": {"name": "nemo", "version": "1.0.0"},
    "clientCapabilities": {},
  }}
  with tempfile.TemporaryDirectory() as cwd, subprocess.Popen(
    ["doubao", "acp", "serve"], cwd=cwd, start_new_session=True,
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
  ) as process:
    try:
      process.stdin.write(json.dumps(request) + "\n")
      process.stdin.flush()
      if not select.select([process.stdout], [], [], 12)[0]:
        raise TimeoutError("No ACP initialization response")
      reply = json.loads(process.stdout.readline())
      result = reply.get("result", {})
      if reply.get("id") != 1 or result.get("protocolVersion") != 1:
        raise RuntimeError("ACP initialization failed")
      capabilities = result["agentCapabilities"]
      print("ACP capabilities:", sorted(capabilities))
      print("Prompt types:", [k for k, v in capabilities.get("promptCapabilities", {}).items() if v])
      print("Extensions:", sorted(capabilities.get("_meta", {})))
    finally:
      if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
          process.wait(timeout=3)
        except subprocess.TimeoutExpired:
          os.killpg(process.pid, signal.SIGKILL)
          process.wait()


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--docs", action="store_true", help="fetch the public OpenAPI documentation")
  parser.add_argument("--all-docs", action="store_true", help="include plugin, app and release documentation")
  parser.add_argument("--runtime", action="store_true", help="compare installed macOS CLI and desktop bundles")
  parser.add_argument("--acp", action="store_true", help="start local CLI for ACP initialize only")
  parser.add_argument("--scopes", action="store_true", help="audit permissions and media markers in OpenAPI schemas")
  args = parser.parse_args()
  if not (args.docs or args.all_docs or args.scopes or args.runtime or args.acp):
    parser.error("choose --docs, --all-docs, --scopes, --runtime or --acp")
  if args.runtime:
    check_runtime()
  if args.scopes:
    check_scopes()
  if args.acp:
    check_acp()
  if args.docs or args.all_docs:
    check_docs(args.all_docs)
