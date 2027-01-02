from scripts.probe_doubao_omniav import call_start_markers, config_markers, dial_host_markers, launch_markers, preconnect_hover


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


def test_dial_setup_requires_order_and_separate_readiness_gate():
  setup = (
    b'async startInternal(e){await this.dependencies.createEngine();await this.prepareSession(n,s,e)}'
    b'async prepareSession(){await Promise.all([e.createSessionConfigs(t),e.getMediaService()]);'
    b'await n.createSession(a);await r.setStartConfig(o);await this.startPreparedSession(r,i)}'
  )
  submit = b'async startPreparedSession(e,t){if(await t,!this.active)return;await e.start()}'
  gate = (
    b'class eh{async startSession(){let e=Promise.resolve(this.config.microphoneReady),'
    b't=Promise.all([e,this.moaBusiness?.start()]);await Promise.all([t,this.adapter.start(t)])}}'
  )
  assert call_start_markers(setup + submit + gate) == {
    "ordered_setup": True, "release_late_engine": False,
    "parallel_readiness": True, "wait_before_start": True,
  }
  swapped = setup.replace(b'await n.createSession(a);', b'') + b'await n.createSession(a);'
  assert not call_start_markers(swapped + submit)["ordered_setup"]
  assert not call_start_markers(setup + submit.replace(b'await t,', b''))["wait_before_start"]
  assert not call_start_markers(gate.replace(b'adapter.start(t)', b'adapter.start()'))["parallel_readiness"]


def test_dial_host_distinguishes_factory_support_from_call_site():
  chunk = (
    b'class eu{async start(){await this.dependencies.createEngine(this.baseConfig.chatConfig.uid,'
    b'{backend:D.Z.Saman,providerInjection:{settings:i.settings}});}'
    b'constructor(e,t,i={createEngine:D.z,resolveConfig:ec}){}}'
    b'class eh{constructor(e,t){this.adapter=new eu(e.baseConfig,{},t),this.observation.bind({})}}'
    b'let d="mmt"===t?eh:L;let _=new d(u),p=f.n();'
  )
  assert all(dial_host_markers(chunk).values())
  override = chunk.replace(b'new d(u)', b'new d(u,dependencies)')
  assert not dial_host_markers(override)["single_service_argument"]
  for addition in (b'bridge:ap,', b'...options,'):
    changed = chunk.replace(b'providerInjection:', addition + b'providerInjection:')
    assert not dial_host_markers(changed)["known_options_without_bridge"]


def test_transport_imports_require_undefined_symbols_and_exact_provider():
  from scripts.probe_doubao_omniav import transport_imports

  table = """
  (undefined) external _first (from libDoubaoMMT)
  (undefined) external _second (from libsscronet)
  (undefined) external _inject_network_injection (from libomni_av_c)
  (undefined) external _inject_network_injection (from other)
  (undefined) external _third (from libDoubaoMMT_extra)
  (defined) external _fourth (from libsscronet)
  """
  assert transport_imports(table) == {"mmt": 1, "cronet": 1, "omni_network_provider": 1}


def test_components_only_counts_selected_bundle_paths(tmp_path, monkeypatch):
  from unittest.mock import Mock
  from scripts import probe_omniav_offline as offline

  library = tmp_path / "Libraries" / "libomni_av_c.dylib"
  paths = [library, library.with_name("libDoubaoMMT.dylib"),
           tmp_path / "elsewhere" / "libsscronet.dylib", tmp_path / "Doubao Browser Framework"]
  dyld = Mock()
  dyld._dyld_image_count.return_value = len(paths) + 1
  dyld._dyld_get_image_name.side_effect = [bytes(path) for path in paths] + [None]
  monkeypatch.setattr(offline.c, "CDLL", lambda _: dyld)
  assert offline.loaded_components(library) == {
    library.name, "libDoubaoMMT.dylib", "Doubao Browser Framework",
  }


def test_playback_markers_keep_task_ids_scoped_to_the_event():
  from scripts.probe_doubao_omniav import playback_markers

  chunk = (b'audioBeginContent:function(A){}(Af(A.audio_begin_content)),'
           b'audioUpdateContent:function(A){ttsTaskId:Am(A.tts_task_id)}(Af(A.audio_update_content)),'
           b'case"firstFrame":g.emit("firstFrame",A.frameId??0,A.ttsTaskId);break;')
  assert playback_markers(chunk) == {
    "query_continue_tts": False, "audio_begin_task": False, "audio_update_task": True,
    "first_frame_id_only": False, "play_end_no_id": False,
  }
