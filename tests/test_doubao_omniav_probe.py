from scripts.probe_doubao_omniav import config_markers, launch_markers, preconnect_hover


def test_config_markers_require_correct_stages():
  builder = "async createSessionConfigs(e){var i=t.chat;sessionConfig:{conversationId:i.conversationId},"
  start = "startConfig:{localCallId:o.localCallId,conversationId:o.conversationId}}async getMediaService("
  serializer = "async setStartConfig(e){var t={conversation_id:e.conversationId}}async setRuntimeParams("
  assert config_markers(builder + start + serializer) == {
    "session_chat_id": True, "start_chat_id": True, "serialized_chat_id": True,
    "browser_builder_stub": False,
  }
  assert not any(config_markers("conversationId:i.conversationId,conversation_id:e.conversationId").values())


def test_direct_call_markers_are_scoped():
  direct = b'prepareWithoutTask:()=>{'
  choice = (b'"voice_chat_enable_rta",{source:eq.Z.serverAB,defaultValue:"0"}'
            b'if(u.y(()=>void 0),"mmt"!==t)return{sdkType:t}}(!0):{sdkType:"speechfe"}')
  for field in ("direct_server_choice", "direct_sdk_branches"):
    assert launch_markers(direct + choice)[field]
    assert not launch_markers(direct + b'enableScenario:' + choice)[field]
  assert not launch_markers(direct + b'{sdkType:"speechfe"}')["direct_sdk_branches"]


def test_server_id_requires_session_started_handler():
  notify = b'this.notifyChatIdOnce(e.sessionStarted?.sessionConf?.conversationID)'
  assert not launch_markers(notify)["session_started_id"]
  assert launch_markers(b'case D.B.SessionStarted:' + notify)["session_started_id"]


def test_preconnect_hover_requires_matching_handler_and_request():
  chunk = b'm=i("ina");button({onMouseEnter:m.N,onClick:r})},ina(e,t,i){s.invoke("voice.mmtAccess.request")}'
  assert preconnect_hover(chunk)
  assert not preconnect_hover(chunk.replace(b'm.N', b'r.N'))
  assert not preconnect_hover(chunk.replace(b'onMouseEnter', b'onClick'))
  assert not preconnect_hover(chunk.replace(b'mmtAccess', b'other'))
