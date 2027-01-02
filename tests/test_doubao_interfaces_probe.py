import json

from scripts.probe_doubao_interfaces import api_summary


def test_scopes_skip_offline_and_detect_media_fields():
  schema = {
    "path": "/open-apis/test",
    "security": {
      "requiredScopes": ["doubao:session:create", "doubao:old"],
      "scopeInfos": [{"name": "doubao:old", "tags": ["offline"]}],
      "supportedAccessToken": ["user_access_token"],
    },
    "requestBody": {"properties": {"pcm_frames": {}, "codec": {"enum": ["opus"]}}},
    "responses": {"example": "audio", "description": "voice"},
  }
  page = "```json\n" + json.dumps({"apiSchema": schema}) + "\n```"
  assert api_summary(page) == (schema["path"], {"doubao:session:create"}, {"user_access_token"}, {"pcm", "opus"})


def test_scopes_markdown_upload_is_not_skipped():
  page = """上传音频
| 请求地址 | `https://open.doubao.com/open-apis/files` |
| 访问凭证 | `user_access_token` |
## 权限要求
- `doubao:file:write`：上传
- `doubao:old`：状态：offline
## 请求体
"""
  assert api_summary(page) == ("/open-apis/files", {"doubao:file:write"}, {"user_access_token"}, {"音频"})
  assert api_summary("# Guide") is None


def test_voice_declarations_do_not_count_as_calls():
  from scripts.probe_doubao_interfaces import voice_entry_markers

  flags = b'n[n.VOICE_CALL=1001]="VOICE_CALL",voice_chat_enable_mmt:{parmas:[]}'
  assert voice_entry_markers(flags) == {
    "enum_declarations": 1, "voice_flag_definitions": 1, "voice_flag_reads": 0,
    "engine_invocations": 0, "session_invocations": 0, "preconnect_calls": 0,
  }
  calls = (b'get("voice_chat_enable_mmt");x.invoke("OmniAVEngine","create");'
           b'x.invoke("OmniAVSession","start");media.preGetMmtAccess()')
  assert all(value == 1 for value in voice_entry_markers(flags + calls).values())
