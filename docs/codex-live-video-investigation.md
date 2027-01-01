# Lark 到 Codex 的原生实时视频调查

更新于 2027-01-01。本文记录 Nemo 的现有链路、订阅直连实验、公开 API 对照和外部复现。

## 目标和验收

把 Lark 浏览器收到的共享画面作为持续的 WebRTC 视频轨，送进使用 ChatGPT 订阅的 Codex 实时会话。验收时在同一通话、同一轨道上切换两张随机数字卡。语音只问画面内容，数字只出现在视频里。模型要依次读对两张卡。记录语音模型直接读出的结果和后台 Codex 委派结果。测试期间只通过媒体轨提供画面。

目前**公开 GPT-Live API 已验证原生视频识别和视觉触发，订阅直连只验证到了视频传输**。没有在这条订阅链路拿到正确的画面结果。接收端解码和内部采帧也不可从客户端日志直接观察。

## 三条不同的链路

| 链路 | 视频怎么走 | Codex 或后台模型收到什么 |
| --- | --- | --- |
| Nemo 工作区里的 Lark 抓帧实现 | Lark → Chromium。遇到画面问题后从可见的远端视频抓一张 JPEG | Nemo 使用同一个 Codex 线程，Codex 通过会议 socket 请求当下的 JPEG。优先选择屏幕共享或最大的可见远端视频，挂断后清理临时文件 |
| 订阅直连 | Chromium → ChatGPT Backend API 协商的 H.264 WebRTC 轨。Hermes 直连可绕过 App Server | 客户端委派观察到文本。强制使用服务端托管的 Responses 委派后，Astra 也报告无画面 |
| 公开 GPT-Live API | Chromium → `POST /v1/live/sessions` 协商的 H.264 WebRTC 轨，项目使用 Platform API Key | `gpt-live-1.2` 能读当前画面。托管的 Responses 委派可获得每次最多 8 张自动采样帧。公开的客户端委派不会自动交付相机帧 |

Nemo 的入口在 `nemo/lark/meeting_voice.mjs` 和 `nemo/lark/meeting_voice.py`，同线程委派在 `nemo/codex_agent.py`。最初的抓帧版本有 350 项本地测试通过。之后的 Lark 跨群试用回报能看见人物，记录与按需抓图链路吻合。该记录没有区分原生转发和抓图。

OpenAI 发布说明确认 ChatGPT 手机端在用户开启摄像头或共享时连续处理音视频，语音模型自己决定何时回应或委派。公开文档描述了 WebRTC 媒体轨和托管委派的采样上限，未公布 ChatGPT 手机端的采样算法。帮助中心将 Codex 排除在实时视频和屏幕共享支持范围外。

[GPT-Live-1.2 发布说明](https://openai.com/index/introducing-gpt-live-1-2/) · [ChatGPT Voice 支持范围](https://help.openai.com/en/articles/20001274-chatgpt-voice) · [公开 WebRTC 接入](https://developers.openai.com/api/docs/guides/voice-webrtc#share-video) · [托管委派的视觉上下文](https://developers.openai.com/api/docs/guides/live-delegation#add-images-and-visual-context)

## 建连协议和参数

- 在 Codex CLI 0.180.0 的 App Server 上用本地模拟 HTTP 接收器截取实际建连参数。请求是 `POST /backend-api/codex/realtime/calls?intent=quicksilver&architecture=avas`，包含 `openai-alpha: quicksilver=v2`、`originator`、`session-id`、`thread-id` 和 `x-session-id`。请求体是 `{sdp, session}`，其中捕获的默认模型为 `gpt-live-1.1-codex`，委派模式是 `client`。Hermes 的订阅直连走同一个 Backend API 入口。
- CLIProxyAPI #32 给漏传的代理请求补上 `quicksilver=v2`。PR 实测到 HTTP 201、H.264 被接受和成功的语音回答。测试里的 `v3` 值用于确认代理尊重调用方覆盖值。#33 进一步记录 SDP、转发包数和关键帧反馈。
- 订阅入口接受建连前挂视频轨、建连后挂轨、建连时带 `initial_items`、显式 `client`、省略 `delegation` 和 `responses` 托管委派。省略委派后仍出现 `delegation.created`，仅含 `input_text`。直接指定 `gpt-live-1.1-codex`、`gpt-live-1.2-codex` 或 `gpt-live-1.2` 的已完成视觉测试都未读对画面。订阅的 `session.started` 未回显最终生效的模型 ID。
- 公开 API 接受报告共享状态的 `session.thinking.append`。订阅入口上的同一事件在实验中被拒绝。进一步使用公开文档的 `session.instructions.append`（`delegation_id: null`）也得到 `invalid_value`，语音和托管委派仍工作，Astra 回报 `NO_FRAMES`。订阅的 `session.context.append` 接受文本上下文并回执，仍未使测试模型看到视频。
- Codex `main` 还存在用于本地 CLI 的 `POST /realtime/v1/voice/connections` 入口。它提交 `app` 和 `transport`，模型放在 `app.model`。分支选择依赖服务端灰度，客户端先建连，再让 App Server 用 `existingCall` 和 `useVoiceBackendObserver` 附加 `/backend-api/codex-voice/live` 观察通道。源码固定请求 `gpt-live-1.1-codex`。这条新链路未做线上视觉测试。App Server 的观察通道连接既有会话，和上传媒体轨是两个步骤。

[Hermes 建连源码](https://github.com/NousResearch/hermes-agent/blob/main/speech/voice/live.py) · [Header PR #32](https://github.com/BierDav/CLIProxyAPI/pull/32) · [诊断 PR #33](https://github.com/BierDav/CLIProxyAPI/pull/33) · [Codex 文本委派解析](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/endpoint/realtime_websocket/protocol_frameless_bidi.rs#L71-L93) · [新入口地址](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/app-server/src/voice_backend.rs#L73-L103) · [建连请求体](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/codex-api/src/endpoint/realtime_call.rs#L139-L171) · [新入口的模型配置](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/tui/src/live_call.rs)

## 实测记录

测试摄像头由浏览器 canvas 生成。语音问题由固定录音供给 Opus 轨。使用独立会话和随机数字，避免模型从文本、提示词、文件或先前轮次读到答案。两条远端链路均使用已有授权。测试媒体不含真实会议音视频。

| 实验 | 公开 API 或本地阳性对照 | ChatGPT 订阅直连 |
| --- | --- | --- |
| 本地 Chromium WebRTC 回环，H.264 `42e01f`，packetization mode 1 | 接收端解码后用 OCR 读对 `73801` | 一次委派从工作目录里残留的本地 JPEG 读到了旧号码。该结果作废。后续移除文件，并用空工作目录或无本地工具的托管委派复测 |
| 单次语音提问和直接回答 | 语音模型读对 `60507` | 在隔离环境中，客户端委派只含提问文本。多轮能正常听见问题，未获得正确数字 |
| 服务端托管 Responses | 语音自动委派后，`gpt-6.3-astra` 读对 `32528`。只用静音并手动触发的那一轮回报 `NO_FRAMES` | 同一后端模型收到托管委派，报告无画面。用 `gpt-live-1.2` 并在初始 SDP 前挂轨的一次发送 1,302 包、331 帧，对端报告零丢包 |
| 视频开关的四组对照 | 开启时读对 `60951`，输入量 5,554 tokens。关闭时回报 `NO_FRAMES`，572 tokens | 开启时发出 583 包、155 帧，对端报告零丢包，`NO_FRAMES`，3,164 tokens。关闭时 `NO_FRAMES`，3,163 tokens |
| 浏览器默认媒体配置，同一轨切两张 720p 卡 | 依次读对 `54647`、`88529` | 画面是 `43818`、`63089`，发送 1,427 包、793 帧，对端报告零丢包，两次 `NO_FRAMES` |
| 说完开场白，安静等待画面变化 | 数字卡出现后主动委派，Astra 读对 `53601` | 初始语音引发了文本委派。此后显示 `30813`，无新委派。发送 1,717 包，对端报告零丢包 |
| 同一视频轨反复补发独立可解码的关键帧 | 发送端编码 17 个 SPS/PPS/IDR 关键帧和 1,773 个 RTP 包。Astra 读对 `50165` 和 `92544` | 发送端编码 13 个 SPS/PPS/IDR 关键帧和 1,198 个 RTP 包，对端报告零丢包。目标是 `49245` 和 `63791`，Astra 两次回报 `NO_FRAMES` |
| 公开 API 的旧模型对照和订阅共享状态事件 | 明确请求 `gpt-live-1.1`，`session.started` 回显该版本。H.264 获得 `recvonly`，发出 524 包、143 帧，对端报告零丢包，Astra 回报 `NO_FRAMES` | 请求 `gpt-live-1.2`，订阅端不回显实际语音模型。发送 `session.instructions.append` 后收到 `invalid_value`，发出 603 包、169 帧，对端报告零丢包，Astra 回报 `NO_FRAMES` |

四组开关对照在关闭视频时仍协商出 H.264，但实际发送 0 帧。正负对照下相同的 SDP 接收方向说明，`recvonly` 本身不能证明模型视觉可用。WebRTC 的 `remote-inbound-rtp` 接收报告支持传输层到达，无从证明服务端解码成功。Responses 用量中的输入 token 是合计值，也无法单独证明图像输入。判断视觉是否打通以读对只出现在视频里的随机目标为准。

公开 API 的 `gpt-live-1.1` 复现了订阅端「H.264 协商成功且有包，但模型没有画面」的现象。官方将原生视频列在 `gpt-live-1.2` 的升级项中。订阅返回没有模型回显，因此这组对照无法区分订阅端实际路由到了旧模型，还是路由到了新模型但会话没有视觉输入。

[WebRTC 远端接收统计](https://www.w3.org/TR/webrtc-stats/#remoteinboundrtpstats-dict) · [从 GPT-Live-1.1 升级](https://developers.openai.com/api/docs/guides/live-migration#upgrade-from-gpt-live-11)

### 订阅语音模型选择与观察通道

使用同一个浏览器测试流程和固定语音提问。每次在视频里显示不同的随机数字。三次 Hermes 直连都使用托管的 `gpt-6.3-astra`，建连配置只改变语音模型字段。另用本地 Codex App Server 建立独立的合成通话，检查常规入口是否也接受不存在的语音模型名。

| 接入方式 | 请求里的语音模型 | 结果 |
| --- | --- | --- |
| 公开 GPT-Live API | 故意使用不存在的 `nemo-nonexistent-voice-model-test` | 建连返回 HTTP 400，错误 `invalid_model` |
| Hermes 订阅直连 | `gpt-live-1.2` | HTTP 201，正常转写和委派。596 个视频包、163 帧，对端报告零丢包。Astra 回报 `NO_FRAMES`，3,138 个输入 token |
| Hermes 订阅直连 | 同一个不存在的模型名 | HTTP 201，正常转写和委派。645 个视频包、179 帧，对端报告零丢包。Astra 回报 `NO_FRAMES`，3,138 个输入 token |
| Hermes 订阅直连 | 省略 `session.model` | HTTP 201，正常转写和委派。564 个视频包、155 帧，对端报告零丢包。Astra 回报 `NO_FRAMES`，3,137 个输入 token |
| Codex App Server v3 | 同一个不存在的模型名 | 通话正常启动并作出语音回答，委派只含 `input_text`。1,676 个视频包、421 帧，对端报告零丢包。语音模型明确报告看不到视频 |

在省略模型的会话上，成功通过常规的订阅观察 WebSocket 附加同一通话。浏览器的数据通道和观察 WebSocket 都收到 `session.started`。观察通道发出空的 `session.update` 后收到 `session.updated`。两个事件的会话对象都只有 `id`、`status`、`expires_at`。观察通道回显的 `gpt-6.3-astra` 出现在 Responses 事件里，属于委派的后端模型。

在已测订阅账户和入口上，建连成功无法确认 `session.model` 生效。同一个 `session` 对象里的托管委派配置生效了，语音模型字段则可能被忽略或回退。三次直连都有视频 RTP，视觉结果相同，托管后端输入用量近似。具体语音模型和视觉能力都没有回显。历史上另有 Codex 版本能因模型选择而返回错误，不能把这次结果外推到所有账户和版本。

[Codex 观察通道源码](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/codex-api/src/endpoint/realtime_websocket/methods.rs#L2374-L2397) · [GitHub 上关于模型选择的历史说明](https://github.com/openai/codex/issues/40140)

### 关键帧对照的复现条件

早期默认编码器有些通话只产生一个关键帧。如果解码器在那个关键帧之后才开始读取，就可能一直看不到画面。测试的 Chromium 未提供 `RTCRtpScriptTransformer.generateKeyFrame()` 实现，改用在同一 canvas 视频轨上每 2.5 秒切换 1280×720 与 960×540。每轮出题时也切一次分辨率，让编码器重新输出关键帧。两边走默认媒体协商，请求 `gpt-live-1.2` 并使用同一个托管后端 `gpt-6.3-astra`。

本地 H.264 WebRTC 回环先确认连续解码四次分辨率变化。用浏览器原样转发的编码帧查看 NAL 单元类型，每个记录到的关键帧都有 SPS（7）、PPS（8）、IDR（5）。远端两路再核对浏览器的 `keyFramesEncoded` 和对端接收报告。这组结果排除了发送端只提供初始关键帧这一解释，仍需上游观测来区分订阅端媒体解码、视觉采样和模型能力配置。

[WebRTC 关键帧接口](https://developer.mozilla.org/en-US/docs/Web/API/RTCRtpScriptTransformer)

## 其他团队的尝试

| 项目 | 已验证结果 |
| --- | --- |
| [Prism #238](https://github.com/BierDav/prism/pull/238) | 订阅端接受 H.264，约 36 秒发出 1,100 包。语音模型和托管 Responses 都未读到画面。项目改用当前快照 |
| [PurplePrompt #18](https://github.com/ssalentin/purpleprompt/issues/18) | 订阅 App Server v3，两种发送端，四通电话和八个目标，正确 0/8。本地 WebRTC 接收器解码并识别 8/8 |
| [Pi Live Voice #681](https://github.com/IgorWarzocha/howaboua-agent-stuff/issues/681) | 订阅 `gpt-live-1.2-codex` 对端报告 505 包零丢失，视觉问题被委派为纯文本。作者提醒客户端委派的输出无法单独证明前台模型是否看得到 |
| [term-llm #1615](https://github.com/term-llm/term-llm/pull/1615) | 订阅接收视频轨后仍认不出形状。原生 WebRTC 模式使用公开 API，订阅提供独立的快照模式 |
| [codex-backend-sdk](https://github.com/B4PT0R/codex-backend-sdk#live-audio-and-video) | 订阅 OAuth 探针协商 H.264 并发送音视频两条轨，其公开记录止于媒体输送 |
| [OpenClaw Talk](https://docs.openclaw.ai/nodes/talk#gpt-live-models) · [OpenDive](https://github.com/elreco/opendive#readme) | 可用订阅登录 Codex，原生摄像头或屏幕流使用另外配置的 Platform API Key |
| [txing #241](https://github.com/mparkachov/txing/issues/241) | 模拟器直发 H.264，后端认出地标。使用 Platform API Key |

查看了 Nemo 的主群与授权 Fork。2026-12-31 08:42 的直接 Backend API 测试的记录是发了 211 帧，数字 `3729` 出现在语音里，视频里的数字和纯色未获识别。08:53 的总结是能传、没识别。用户记得另一次用订阅 Backend API 直连成功，目前未在已查记录中找到能够区分原生视频与其他视觉输入的那次会话。

## 尚待验证

- 对齐订阅会话中实际生效的语音模型和视觉能力。浏览器数据通道和观察 WebSocket 均未暴露这两项。进一步判断需要同一会话的服务端模型路由和能力标记，或服务端解码帧数、送给语音模型的视觉采样数，以及送给托管 Responses 的图像输入数。
- 查到真正订阅成功的公开案例或历史会话时，对齐登录类型、端点、服务端实际回显的模型、SDP 和原始委派结果。在同一通话用两张随机卡检验一次。
- 新的 Codex Voice Backend 需要单独验证。可用的证据是公开客户端正式启用时实际请求的模型、媒体协商结果和端到端识别结果。
