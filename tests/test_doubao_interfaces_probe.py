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
