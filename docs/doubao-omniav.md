# 豆包个人账号 OmniAV 原生语音实验

2027-01-02 更新。目标是让每场 Lark 会议使用独立的豆包原生双向语音会话，直接交换 PCM，保留原生音色和打断能力。验收要求包括无需启动豆包 GUI、无需切换系统默认输入、无需 BlackHole、无需文字识别和再合成。

**当前结论**：独立进程能加载本机豆包的动态库，创建本地会话，提交音频并观察本地播放器。2027-01-02 的联网重放宿主（`scripts/probe_omniav_networked.py`）已在独立进程中建立已授权的个人账号云端语音会话并收到 `sessionStarted`（见下文“联网重放宿主完成个人账号会话”）。现有 [桌面通话路径](doubao-desktop-voice.md) 仍依赖桌面程序和系统默认输入切换。二者的实验结果不能互相替代。

独立宿主已把 BlackHole 录音器和播放器同时注册到一个本地会话，三轮通过。见 [挂接与对照实验](doubao-input-routing.md#同一媒体会话挂接录音器与播放器)。该测试不启动云端会话。

### 个人账号授权核查

本机 `doubao 2.43.1` 的 `--help` 列出账号登录、会话恢复与导出，没有找到原生语音建连或把登录态交给外部音频引擎的命令。[豆包开放平台权限说明](https://open.doubao.com/document/store-app-development/development-configuration/request-and-manage-api-permissions) 提到可以用户身份发起会话，具体支持范围取决于接口。[OpenAPI 调用流程](https://open.doubao.com/document/doubao-developer-guide/openapi-call-flow) 描述了豆包工作中的 Agent 消息同步。此次未找到明确允许独立 OmniAV 客户端建立个人账号实时语音通话的接口说明。[火山引擎实时语音接入说明](https://docs.volcengine.com/docs/real-time-communication/integrate-software-application?lang=zh) 使用单独开通的服务凭证，不能据此确认个人账号互通。本次未读取或转用桌面登录凭证。

## 公开接口复查

```sh
python3 scripts/probe_doubao_interfaces.py --docs --acp
```

[复查脚本](../scripts/probe_doubao_interfaces.py) 两个选项可以分开运行。与禁网实验分开执行。--docs 联网读取[官方 OpenAPI 索引](https://open.doubao.com/llms-docs/zh-CN/llms-7690417548168498389.txt)及所列 Markdown。--acp 在临时工作目录运行本机 CLI，允许其正常联网，仅请求 ACP v1 initialize，打印能力名称后退出，不创建或加载会话，不发提示词或音频。本机禁网握手超时，正常联网时返回成功。

2027-01-02 的结果如下。

- CLI 2.43.1 只在 promptCapabilities 中声明 image。扩展仅有 _ext/session/executing_session。未声明实时语音授权或媒体连接。即便将来出现 audio 输入，也要另验双向音频。
- 官方索引 33 篇文档中，语音、音频、audio、voice、OmniAV、WebRTC 和 PCM 关键词只命中[上传文件](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/file/create.md)。该接口返回文件资源。[提交事件](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/session-event/create.md)要求 user.message 包含非空白文本。[单请求回复流](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/session-event/stream.md)使用 SSE，事件描述文本、推理摘要、产物和消息状态。没有找到面向个人账号的 OmniAV 建连授权。关键词搜索只能反映当时的公开索引。
- 桌面 2.43.6 的浏览器 scripting.sdef 列出浏览器操作，没有专用通话命令。应用包注册 URL scheme 并不代表存在向第三方交付通话授权的接口。

同日补查了 CLI 的发布版本和当前账号的实际模型目录。以下命令只查询版本和目录，不创建对话。

```sh
npm view @bytedance/doubao-cli dist-tags --json
doubao --version
doubao model list
```

当时 npm 仅列出 latest 2.43.1，与本机一致。当前账号列出 20 个模型，输出中没有实时语音标识。目录查询成功只说明 CLI 能访问模型列表，不能用模型名称推断媒体能力或授权。桌面 2.43.6 主应用和内嵌浏览器的 Info.plist 都没有声明 NSServices。内嵌浏览器带有 AgentInfraService、RemoteMacService 和 McpService 三个 XPC 服务，服务名称本身不能证明可供外部进程发起通话。此次未调用这些内部服务。

当前未发现能让独立进程通过上述渠道获得个人账号语音会话的方法。复查时重点看是否新增通话授权范围、媒体会话创建和原生双向音频接口。只看到消息权限或文件上传不足以进行云端验收。

### 扩展核查个人插件与系统授权

运行 `python3 scripts/probe_doubao_interfaces.py --all-docs --acp`，从[平台总索引](https://open.doubao.com/llms.txt)动态枚举 5 个目录。2027-01-02 复查 192 篇公开文档，9 篇命中媒体相关词，逐一核对后有两处值得区分。

- [MCP Apps 扩展规范 §4.2](https://open.doubao.com/document/plugin-docs-center/03-mcp-apps/mcp-extension-development-spec.md) 的 `doubao.createConversationWithMessage` 允许首条消息包含 audio 内容块。它由宿主提供，仅回报 submitted 或 drafted，不返回 conversationId 或媒体流。本次没有实际发送消息。
- [系统权限](https://open.doubao.com/document/plugin-docs-center/build/server-integration/system-permissions.md) 中 `scope.record` 管理麦克风访问，授权后平台不会自动向工具透传音频。音频播放组件也未提供获取原生回复流的授权。

未发现公开接口可以把个人账号原生双向语音授权交给独立进程。该结论仅覆盖公开索引和本机 CLI 的能力声明，未验证合作伙伴接口。

## 随包内部接口复查

在 macOS 豆包 2.43.6 上运行 `python3 scripts/probe_doubao_omniav.py`。脚本用 nm 对比框架直接导入和库导出，静态读取随包的 `Resources/local_webcontents/apps/entry-main/main.js`，不加载库、不执行 JS、不读取用户目录。符号和事件提取依赖此版本布局。未直接导入不能排除动态调用。

- **窗口管理**。主应用暴露的 `desktop.voice-call.launch` 承载任务和当前通话状态。前端订阅侧移除了 transactions。`voice.callWindow.probe` 按窗口标识检查窗口响应。没有证据证明这两项能由独立进程拨号。另有同名的 startVoiceCall 指向联系人视频聊天邀请，不能用于豆包 AI 通话。
- **媒体控制**。随包 JS 可见 OmniAVMediaService.createSession、OmniAVSession.start、openMic、muteMic、pausePlayer、resumePlayer 等调用。openMic 在该封装中没有设备参数。框架直接导入录音器和播放器的获取、启停或暂停恢复函数。库导出的外部录音器注册和 PCM 送帧接口没有出现在这组直接导入中。
- **事件内容**。该段分发器提取到 9 种事件。firstFrame 只携带帧编号，audioRecorderAmplitude 与 audioPlayerAmplitude 携带幅度。audioUpdateContent 只有任务标识和 4 个时序字段。以上事件均未暴露可供 Nemo 播放的音频样本。sendInputMessage 的通用参数也不足以证明可以发送原生音频帧。
- **授权边界**。这些都是桌面应用内部调用。没有验证独立进程可获得已授权的会话句柄，也没有验证无需 GUI 的拨号入口。没有请求线上私有服务。若后续版本在客户端桥接层增加外部音频设备选择或双向音频帧事件，优先复核这两项。

### 拨号任务与窗口的关系

2.43.6 随包的 `extensions/ai-views/static/js/async/async-skill-bar-item.js` 包含拨号发起逻辑。此前观察到的订阅接口隐藏了 transactions，但同一客户端的发起模块持有可写状态。符号探针现在也报告发起模块、窗口桥接方法和原生框架中的语音 URL 字面量。

1. 发起模块从当前对话读取 chatId 和 chatKey。它要求已有来源窗口标识，缺失时报 voice_window_id_missing。addTask 登记启动任务，任务含对话、来源窗口和启动尝试信息。
2. 客户端异步发布上下文快照和麦克风权限状态。源码中的 publishSnapshot、publishPermission 在 createWindow 之前出现，不保证两个异步操作都先完成。
3. 客户端调用宿主的 `neotix.voiceChat.createWindow`。已有非本地会话可以携带 cid，本地临时会话省略该字段。主进程 consume 逻辑核对窗口和任务引用，保留来源会话，通话连接时还会更新实际 cid。不能仅凭窗口打开就认定目标会话接通。
4. 静态发现 12 个 voiceChat 窗口方法，涉及创建、关闭、最小化、恢复和提示窗口等。未见接管音频或授予外部客户端身份的方法。

**URL 对照**。框架中有 `doubao://doubao-voice-chat` 字面量，Nemo 的 AX 核验读取的是 `chrome://doubao-voice-chat` 窗口。两个 scheme 不同。以下只查询系统应用映射，不打开任何链接。

```sh
swift -e 'import AppKit
for s in ["doubao://doubao-voice-chat", "doubao://nemo-unregistered-control"] {
  if let app = NSWorkspace.shared.urlForApplication(toOpen: URL(string:s)!) {
    print(s, Bundle(url:app)?.bundleIdentifier ?? "?")
  }
}'
```

两个地址均映射至 `com.bot.pc.doubao.linkrouter`。虚构地址同样命中，说明这个结果只能证明 scheme 有处理程序。未把它接入自动参会。验收须验证目标会话、唯一采集进程、BlackHole 输入、实际接通与挂断清理。仅验证 URL 返回成功不够。

### 2027-01-02 本机单次深链测试

经授权对不带参数的 `doubao://doubao-voice-chat` 调用一次 NSWorkspace.openURL。预检确认路由处理程序、无活动豆包录音、BlackHole 空闲。当前未取得可核验的对话 ID，未传 cid。临时将系统输入从 USB MIC Pro 切到 BlackHole 2ch。未加入会议、未发送音频。

- 系统返回成功。轮询 60 次，每次间隔至少 200 ms。豆包浏览器窗口数从 0 变到 1，CG 窗口标题为带路由后缀的深链，未观察到豆包录音进程或带 cid 的原生通话浮窗。
- 复核时前台为 loginwindow，AX 窗口对象返回 AXApplication，窗口树观测受限。不能据此推断解锁后、带有效会话上下文的行为。
- 系统输入已恢复为 USB MIC Pro，复核 active=0，BlackHole 空闲。定向关页后窗口仍在，AppleScript 关闭请求超时。此版本上不能把 URL 投递成功当作接通。没有自动重试或回退拨号。

### 2027-01-02 解锁后带 cid 复测

解锁后通过 AppleScript 仅关闭上次遗留的测试页，确认浏览器窗口数归零。读取豆包当前对话页的数字 ID，投递前再次核对对话未切换。向本机豆包链接处理程序投递一次 `doubao://doubao-voice-chat?cid=<当前对话ID>`，未写入真实 ID，未点击电话按钮，未加入 Lark 或发送测试音频。

| 检查 | 结果 |
| --- | --- |
| NSWorkspace 接受链接 | 是 |
| AX 出现 chrome://doubao-voice-chat 页面且 cid 与当前对话一致 | 是 |
| 60 次采样中出现正在录音的 Doubao Browser Helper | 否 |
| 测试窗口关闭、BlackHole 空闲、USB MIC Pro 恢复 | 是 |

每次轮询先等待 200 ms。此次仅确认能定位到匹配对话的语音页面，未验证通话接通、账号授权或媒体传输。与首次测试相比，同时改变了解锁状态与 URL 参数，不能单独归因于 cid。正常桌面路径还会登记任务、发布上下文并检查权限，目前没有证据说明深链完成了这些步骤。保留现有的进程输入核验，不将页面命中作为桥接成功条件。

### 窗口怎样接收拨号任务

`python3 scripts/probe_doubao_omniav.py` 还会只读解析 `Resources/local_webcontents/biz/biz.pak`。2.43.6 的 DataPack v5 内有 gzip 压缩脚本，直接搜索文件会漏掉它们。脚本只解压到内存，按特征匹配，不执行客户端代码。资源编号与压缩后的局部变量名可能随版本变化，匹配失败时要重查。

在本机资源 8729 里，窗口从 URL 读取 cid，等任务状态准备好后选择任务。

| 输入 | 选择逻辑 |
| --- | --- |
| 已有对话 ID | 在候选中查同一 conversationId，优先 confirmed；如果找不到则继续等待 |
| 无 ID、0 或 local 开头 | 查找同类未绑定对话的任务，没有时允许进入 prepareWithoutTask |
| 匹配任务 | 取回 snapshot 和 permission，执行授权和配置 |
| 无任务直接启动 | 构造新对话，仍需客户端登录、设备上下文和麦克风授权 |

任务等待函数默认超时 30 秒，候选包括 confirmed 和创建不足 120 秒的 queued 任务。启动就绪统计同时要求服务端确认和本地开麦。上一轮带 cid 实验未观察到超时事件，也未观测到任务队列，不能确认当次失败原因。静态条件能解释为什么仅打开页面不足以接通。

资源 11152 声明桌面全局快捷键。Mac 默认 Option+S 创建通话、Option+Q 挂断、Option+I 打断。默认值不证明本机已注册或一定选用前台对话。不要盲发按键，尤其不能把全局挂断用作未核验会话的清理方式。该路径仍依赖桌面登录环境，不能直接用于无 GUI 部署。

### 2027-01-02 解锁状态下无 cid 复测

一次投递无参数深链。测试前没有活动通话或豆包浏览器窗口，BlackHole 空闲。0.54 秒观察到语音页面，未获得 cid。页面显示「当前通话连接已断开」「请返回原会话，重新发起语音通话」，按钮为「关闭」。共观察 36.15 秒，未检测到豆包录音进程。测试没有加入会议或发送音频。随后确认浏览器窗口归零、无活动通话、BlackHole 空闲，默认输入恢复为 USB MIC Pro。

本机资源 11630 将这条文案与关闭按钮用于不可直接重拨的分支。对应的资源 8729 中，重拨判断要求已明确选中无任务路径，或已有任务快照。初始状态未完成选择时也可能显示相同文案。不能仅凭这个页面断定缺少某个字段或账号授权失败。此次没有观测到可用的直接通话，不能把无参数深链作为自动拨号或失败重试路径。后续应从原会话原生发起动作入手，同时保留会话 ID 与实际录音进程核验。

### 2027-01-02 解锁状态下的全局快捷键实测

在 macOS 上核对当前豆包对话有非空数字 ID、没有活动通话和通话窗口、BlackHole 空闲。将豆包主程序置前，等待运行循环处理激活事件并重新核对前台 PID 和对话。第一次激活检查未通过，在发键前退出。后续用 NSWorkspace 当前前台 PID 复核，通过后将默认输入从 USB MIC Pro 暂时切至 BlackHole 2ch，发送一次 Option+S。没有点击电话按钮、入会或注入测试语音。

| 发键后观察 | 实测 |
| --- | --- |
| 发现语音窗口 | 约 0.21 秒 |
| 首次检测到豆包输入进程 | 约 1.86 秒 |
| 窗口状态 | 请开始说话 |
| 约 7.93 秒时 | 输入仍活动，CoreAudio 检查通过，只有目标进程直接读取 BlackHole |
| 会话身份 | 主窗口对话没变，语音窗口 URL 未读到非空 cid |

测试窗口的 AX 关闭按钮没有结束通话，第一次清理保留了 BlackHole，避免正在采集的豆包切回实体麦克风。复核唯一语音窗口、唯一活动豆包进程及其输入路由后，发送一次 Option+Q。窗口和录音进程均已释放，恢复 USB MIC Pro，独立复核 BlackHole 空闲。

此结果证明免鼠标拨号、进入待说话状态及挂断。未证明双向语音、唤醒词、打断或原对话上下文。无任务准备分支标记 isNewConversation，但未观测到这次实际执行了哪个分支。仅凭主窗口对话没变不能确认语音会话身份。生产路径保留会话 ID 核验，不把快捷键作为自动回退。后续需要在授权的独立测试对话中用可区分的语音问题与该对话的新增记录交叉验证。快捷键仍依赖已登录且解锁的桌面。

### 接通后怎样确定对话归属

2.43.6 的资源 8729 里，MMT 的回复块可以通过 `notifyChatIdOnce` 提供 conversationId。`onGetChatId` 更新 `resolvedChatId`，读取配置时优先使用这个值。状态同步可以在连接时调用 `markCallConnected`，也可以在 ID 变化时调用 `setCallCid`。本机静态探针新增的四项均命中。无法据此确认运行时分支、ID 出现时间或窗口 URL 是否随之更新。

验证时在拨号前记下主对话的历史边界及近期会话列表。只向独占虚拟输入的测试通话送入一句合成算术题。挂断后核对原对话追加的轮次与新建对话，要求问题同时包含两个随机操作数，另核对答案和进程回传电平。若没有唯一匹配，归属仍未知。电平只能说明有声音，导出文字也不能证明实际播报内容。事后归属不能替代会议音频送出前的身份核验。

## 从哪里继续

仓库提交 `7da855e` 保留了 [符号探针](../scripts/probe_doubao_omniav.py)。上次实验中的 `scripts/test_omniav_pcm_offline.py`、`scripts/probe_omniav_startup.py` 和 `scripts/omniav_probe_log.c` 后来被清理。本次从历史实验记录恢复了离线部分，增加独立收发对照，放在 [离线探针](../scripts/probe_omniav_offline.py)。旧文档 `docs/mmt-browser-probe.md` 记录的是另一组 Web SDK 实验，使用 440 Hz 和 880 Hz 模拟音频。它没有验证个人账号通话。

本机环境为 macOS、Python 3.14、豆包桌面版 2.43.6、Doubao Browser Framework 147.0.7727.149。应用包中有原生启动器和独立浏览器框架，未发现 Electron Framework 或 app.asar。语音库位于浏览器框架的 `Versions/Current/Libraries/libomni_av_c.dylib`。在仓库根目录运行以下命令。

```sh
python3 scripts/probe_doubao_omniav.py
python3 scripts/probe_omniav_offline.py
```

第一条检查库导出和浏览器框架的直接导入。第二条使用 macOS sandbox-exec 分别启动禁网子进程，不读账号凭证，不入会。音频样本在内存生成。探针使用实验推断的 ctypes 声明，仅接受 SHA-256 为 `2ca6c754ae711b7b5de34fae9903038caf6340aba1eadd87432ffa2feb5ce01e` 的库。版本变化时应重新核对帧布局、函数签名、回调生存期和所有权。探针退出成功只代表离线检查运行完成，需单独查看 startup 的异步状态。

## 本次复测

输入为 16 kHz 单声道 PCM16，每帧 20 ms、640 字节。播放器数据为 24 kHz 单声道 PCM16，每帧 10 ms、480 字节。两个方向各用独立的测试序列。表中“发送”指调用 `omni_media_session_send_audio_frame` 返回 0，“播放”指直接调用 `omni_av_audio_player_play_frame`。所有媒体组的会话都没有启动，状态为 0。

| 组别 | 绑定 Mac 播放器 | 发送帧 | 播放帧 | 播放器回调帧 |
| --- | --- | ---: | ---: | ---: |
| control | 否 | 50 | 100 | 0 |
| bound | 是 | 50 | 100 | 100 |
| play-only | 是 | 0 | 100 | 100 |
| send-only | 是 | 50 | 0 | 0 |

两组 100 帧的回调均按顺序逐字节匹配播放器输入。单独发送 50 帧没有回调。此前的 100/100 结果只证明本地播放器观察器工作，不能用来证明服务端收到了上行音频或返回原声。

- `no-coreaudio` 额外禁止查找 `com.apple.audio.*` 服务，Mac 音频引擎初始化返回 `-1`。恢复服务访问后初始化返回 0。这个结果说明该播放器路径依赖系统音频服务，是否必须打开实体设备仍需独立验证。
- `startup` 不绑定 Mac 引擎，不送音频，使用空启动配置。启动函数返回 0，异步状态先报告 `startSession without startLink`，随后出现 `start link` 和 `-1010 Disconnected / startLink, createTransport failed`，停止前状态为 0。离线环境下不能据此判定账号鉴权失败。
- 本机另查了 Core Audio 的 `kAudioProcessPropertyDevices` 输入作用域，46 个可查询进程均返回只读，包括 Lark Helper 和 Doubao Browser Helper。这个属性可用来核对路由，无法据此指定进程麦克风。

## 会话创建参数和启动参数对照

运行 `python3 scripts/probe_omniav_offline.py --startup-only`。需要 clang++。脚本在临时目录编译 [本地日志观察器](../scripts/omniav_offline_log.cc)，仅统计四种固定诊断，不转储 SDK 日志。每组独立进程，禁止网络和 Core Audio 服务查找，不提交音频、不读取个人凭证。完整离线测试也包含下述九组启动对照。

| 组别 | create_session 的 mmt_config | set_start_config 的 mmt_config | 本地诊断 |
| --- | --- | --- | --- |
| startup | 无 | 无 | 缺少 mmt_app_id |
| startup-late | 无 | 含占位 ID | 缺少 mmt_app_id |
| startup-no-id | 仅 biz_id 和 stream_app | 无 | 缺少 mmt_app_id |
| startup-create | 同上并增加占位 ID | 无 | appInfo 为空 |

四组启动调用都返回 0，随后异步报告 -1010、createTransport failed，停止前状态均为 0。脚本断言每组命中预期的本地诊断。该版本在创建阶段接收测试 ID，启动时补同一份配置没有消除报错。占位值仅帮助区分本地检查顺序，未验证 ID 有效性。

## 宿主信息对照

符号探针确认浏览器框架直接导入宿主信息接口 `inject_appinfo_injection`。在上述 startup-create 组基础上，独立宿主为同一版本的库提供合成信息，保持 mmt_app_id 占位值和其他参数不变。测试只在禁网子进程内运行。脚本检查字段读取标志和预期日志，不读取真实设备标识。这里的 device 对应宿主的 getDeviceId，与 CoreAudio 麦克风 UID 无关。

| 组别 | 哪些字段返回非空测试值 | 3 秒内的本地诊断 |
| --- | --- | --- |
| startup-empty-host | 无 | 创建传输失败 |
| startup-app | 仅应用 ID | 创建传输失败 |
| startup-no-device | 除设备标识外全部 | 创建传输失败 |
| startup-device | 仅设备标识 | 出现 createTransport with config |
| startup-test-host | 全部 | 出现 createTransport with config |

五组都观察到应用 ID、更新版本、设备标识、系统版本和设备型号的读取，未观察到应用名或渠道读取。前面三组出现 -1010，后两组在观察窗口内没有连接成功事件。五组停止前状态均为 0。以上只说明宿主设备标识是否为空会改变本地初始化路径，不能推断服务端认可测试值，也不能据此判断登录状态。尚需确认受支持的个人账号授权入口及其提供的应用和设备上下文。

## 历史启动实验及剩余问题

上次探针记录显示，默认配置在禁网和允许联网两种条件下均报告缺少 `mmt_app_id`。测试占位 ID 使初始化继续到缺少 `appInfo`，补充测试元数据后日志出现 `createTransport with config`。这些是历史诊断，本次仅在禁网环境用合成 appInfo 复测。进入创建函数与成功连接是两个独立阶段。

本版本框架直接导入 SDK 创建、媒体服务、会话创建、启动配置、启停、录音器启停及播放器暂停和恢复。库还导出外部音频处理器、帧发送、注册播放器及观察器接口。符号探针没有发现框架直接导入上述外部音频接口，动态调用情况未知。

后续按以下顺序验收。

1. 先确认个人账号是否有可供独立进程使用的受支持会话创建入口、运行配置和授权方式。现有 CLI 登录、公开 MMT 服务凭证和桌面原生会话之间的互操作性均未验证。
2. 独立进程建立会话后，记录异步连接成功事件。只提交带随机问题的语音，禁止本地直接喂播放器，验证返回原声准确回答并能被打断。
3. 同时运行本机 Lark，核对默认输入和 Lark 实际采集设备，验证无需切换设备、无本机外放。并行两场会话发送不同问题，核对音频、上下文与挂断清理互相独立。

### 2027-01-02 合成语音测试在送音前中止

Option+S 后 0.22 秒出现通话窗口，1.87 秒开始采集。确认独占 BlackHole，窗口显示请开始说话。启动 48 kHz 静音回传 tap 后约 0.1 秒，路由检查未通过，没有向豆包发送题目。Option+Q 已挂断并恢复 USB MIC Pro。三次对比最近 30 个会话均发现一条新增空会话，原对话时间戳未变、无新增轮次。缺少可匹配的问题，无法确定归属。

用独立本地进程在 BlackHole 上读写静音，另一个进程只对它建立私有 tap。启动前检查通过，启动后连续四次失败。Core Audio 将采集器自身列为活动输入，但成功返回零个公开输入设备。修复后仅在私有 tap 已启动、已指定目标进程且空列表属于当前采集器 PID 时放行。仍拒绝查询失败、其他进程空列表和任何额外 BlackHole 读者。同一静音实验启动后四次均通过。尚未重新拨号验证。

### 2027-01-02 修复后快捷键语音问答复测

本次 Option+S 在主窗口已有数值对话 ID 的情况下启动。0.21 秒看到窗口，3.61 秒检测到豆包开始采集。确认唯一输入进程独占 BlackHole 后建立 48 kHz 私有静音 tap。使用本机合成的 4.8 秒测试问题“请问，五十加上二十一等于多少？请只说答案。”，没有向客户端提交文字。前五次按秒统计超过阈值的音频块为零，第六次累计 55 块，此后至第 18 次没有增加。只统计单声道浮点采样绝对值超过 0.01 的块，未存录音，无法逐字核对实际播报，也未另测扬声器。

挂断前仍未看到窗口 URL 携带 cid。Option+Q 发出后 tap 报 disconnected (-1)，测试程序在通话退出后才设置停止标记。问答期间没有提前断开。已确认通话退出、BlackHole 空闲、默认输入恢复 USB MIC Pro。

对比前后最近 30 条记录，原对话更新时间没变且无新增轮次。唯一新增会话仅一轮，问题包含两个测试操作数，导出回答恰为“71”。这次快捷键问答落入新会话。不能据此保证其他版本、设置或已有拨号任务时也会新建会话，更不能用最近一条会话替代拨号前的身份校验。

本实验仍依赖解锁的豆包桌面客户端和临时切换系统默认输入。未接入 Lark，未验证同机并发、独立进程授权或无 GUI 拨号。生产逻辑继续要求匹配指定会话。

### 2027-01-02 快捷键语音会话能否交给 ACP

对上一节合成算术题所在的唯一新对话做两次加载检查。CLI 2.43.1 的 --export 可按数字 ID 导出这一问一答。ACP v1 宣告支持 loadSession 和 session/list，返回的第一页有 16 个 UUID 形式的 ID，仍有下一页。没有据此判断全部会话。直接查目标数字 ID 的本机 acp:conversation 反向索引，没有映射。将数字 ID 作为 session/load 的 sessionId 两次均收到 -32002（找不到会话）。前后导出的问答相同。账号模型列表 20 项，名称和 ID 未命中 audio、omni、voice、语音或实时，不能单凭名称判断底层媒体能力。

复测用 `.venv/bin/python -m scripts.probe_doubao_session <测试对话数字ID>`。仅对自己用于测试的对话运行。探针使用临时工作目录并启动登录的 CLI，核对非空历史，尝试数字 ID，如存在唯一且双向一致的映射再试 ACP ID。丢弃历史通知，不打印对话内容或 ID。不会在 -32002 时创建新会话，不发提示词或音频。测试命令为 `.venv/bin/pytest tests/test_doubao_session_probe.py tests/test_doubao_agent.py -q`。

结论限于这个快捷键创建的会话。不能把 --export 成功当作 ACP 可续接，更不能把 ACP 加载成功当作 OmniAV 语音授权。此方向是桌面语音到 ACP，反向从已有 ACP 会话无 GUI 发起原生通话仍未验证。生产流程不按最新会话猜测归属。

### 2027-01-02 从对话到媒体启动的静态核对

复测用 `.venv/bin/python scripts/probe_doubao_omniav.py`。2.43.6 的发起模块、资源 8729 和 entry-main 都匹配以下结构。探针只检查代码特征，没有读取账号数据、运行时配置或实际媒体请求。压缩变量名变动会造成漏报。

1. 对话内拨号的发起模块将空 ID、字符串 0、local 前缀判为新对话。窗口构造 chatConfig 时，新对话使用占位值 0，旧对话优先使用快照中的 conversationId。callId 和 chatId 是不同字段。
2. 无任务分支有登录账号检查，还读取服务端下发的 RTA 选择项。关闭时选择 speechfe，开启时继续选择 SDK，只有选到 mmt 才准备相应配置。通话服务也按 SDK 类型分支。不能根据 Option+S、出现语音窗口或返回了正确答案判断实际 SDK。此前算术题实验验证了原生桌面通话，离线队列实验验证了独立 OmniAV 录音器，二者之间尚缺运行时关联。
3. 在 MMT 分支，适配器把 chatId 放进创建配置的 chat.conversationId。主应用的原生构造器在 sessionConfig 和 startConfig 都准备了对话字段。适配器先创建会话、订阅事件，再提交启动配置，序列化时使用 conversation_id。该版本同一模块的 browser backend 对 createSessionConfigs 显式抛出未实现错误。此观察只适用于该实现，不能外推到所有网页客户端。
4. 提交 start 后仍需等 SessionStarted。该事件处理器可直接将服务端返回的 conversationID 传给 notifyChatIdOnce，无需等首条回复。回复块也有通知路径。已有任务快照的重拨分支能把新对话的已解析 ID 写回快照，并将新对话标志改为假。未看到仅凭外部数字 ID 创建该快照的入口。
5. 上述字段负责会话归属。未发现由这些字段向独立宿主授予个人账号语音权限的机制。下一次实测优先核对客户端允许导出的通话诊断中的 SDK 类型和连接事件，只记录类型、时序和 ID 是否一致。未确认分支之前，不把独立 OmniAV 结果当作桌面通话的设备隔离证明。

回归测试 `.venv/bin/pytest -q tests/test_doubao_omniav_probe.py tests/test_doubao_session_probe.py`，本次 6 项通过。

### 2027-01-02 确认算术题实测的语音引擎

在本机运行 `.venv/bin/python scripts/probe_doubao_voice_trace.py 2027-01-02T14:58:10`，默认查询 45 秒。系统 AudioToolbox 的 AQ 队列创建事件与豆包本机诊断日志中的 OMNIAV 事件使用同一 PID。14:58:16 创建队列，14:58:19 原生 AVPCMacAudioRecorder 启动，14:58:26 原生播放器发生 playback_render，14:58:43 录音停止。录音区间内也出现 mmt_link_service.cpp 活动。与前述测试送音后第六秒出现回传、随后挂断的记录一致。判定这次使用 OmniAV/MMT。未逐字核对播报内容，不推断其他账号或下次拨号一定走同一路径。

脚本仅接受当天本地时间及 1 到 120 秒窗口，按 PID 和时间匹配，不打印原始日志、对话内容或账号信息。日志缺失、进程不一致或多个候选均不能给出唯一结论。建议紧接测试运行，跨天或轮转后无法保证复查。测试见 tests/test_doubao_voice_trace.py。

另查 2.43.6 资源 8729 与 9015，speechfe 分支引用 YIn 的 16 kHz 录音器和 Opus 解码器。录音器通过 getUserMedia({audio:true}) 初始化，未指定输入设备 ID，录放分别使用 AudioWorklet。观察到设备列表变化检测，不代表能够指定设备。此路径没有提供本次通话所需的独立选麦入口。

优先继续验证 OmniAV 原生设备控制。离线队列实验与实际通话已确认涉及相同录音器类型，但独立宿主的设备绑定仍不作用于已登录桌面进程。未发现个人账号授权交接方式。

### 2027-01-02 实际会话确认与离线启动对照

在这台 Mac 上复核当天三次已结束的桌面实验。运行 `.venv/bin/python scripts/probe_doubao_voice_trace.py 2027-01-02T14:58:10 --startup`，另两个起点为 14:42:39、14:54:20。下表是距该进程第一条 MMT startSession 日志的毫秒数，保留到毫秒后取整。只匹配本机日志事件，未直接观察服务端，也没有复用登录凭据。

| 场景 | 传输 connected | onSessionStarted | 原生录音 startRecord | 首次 playback_render | stopRecord |
| --- | ---: | ---: | ---: | ---: | ---: |
| 静音后手动清理 | 86 | 965 | 1003 | 未见 | 26050 |
| 回传保护中止 | 1 | 961 | 1005 | 未见 | 2410 |
| 算术题 | 6 | 2849 | 2896 | 10279 | 26772 |

三次均在传输连通后收到会话启动确认，随后才启动 Mac 原生录音器。算术题一轮从传输连通到会话确认间隔约 2.84 秒。渲染相对整个启动请求计时，不能当成语音问答延迟。前两次没有送音，仍能确认会话启动。此检查限同一 PID、短时间单通话，无法验证目标对话 ID 或账号归属，不能用作生产授权判断。

对照命令 `.venv/bin/python scripts/probe_omniav_offline.py --startup-only`。九组独立宿主均禁网，七组出现 startSession 字样，全部未见 onSessionStarted 或 playback_render，停止前状态均为 0。未联网也未提供真实账号，不能以此推断服务端拒绝授权。以后独立宿主实测至少应有会话确认，再用独立问题核验回复。

补查本机 2.43.6 应用包中的主应用、辅助应用及扩展 Info.plist，未发现可交接通话的 NSServices 或声明的语音 Intent。主应用声明网页浏览活动，发现的扩展是 FinderSync，未找到 Metadata.appintents。仅覆盖随包声明，不证明不存在其他集成渠道。当前没有找到供外部进程使用的个人账号授权入口。

回归测试 `.venv/bin/pytest -q tests/test_doubao_{voice_trace,omniav_probe,session_probe}.py`，10 项通过。

### 2027-01-02 个人账号 OAuth 权限与媒体接口复核

运行 `.venv/bin/python scripts/probe_doubao_interfaces.py --scopes --acp`。前者只读取公开索引和文档，不发起授权。后者仅做 CLI 初始化。与此前对 192 篇文档搜关键词不同，这次检查 [OpenAPI 子索引](https://open.doubao.com/llms-docs/zh-CN/llms-7690417548168498389.txt) 中各接口的身份、权限和结构。

33 篇中有 17 篇含 apiSchema，检查路径、未标记 offline 的 requiredScopes、参数、请求和响应，排除示例及描述。另 8 篇业务接口按 Markdown 表格和正文检查。共 18 个不同权限名。余下 8 篇为调用流程、认证授权、用户信息和事件或接入指南，未计入接口统计。该检查不能枚举未公布的权限，也不能判定某账号的实际授权。

- 会话创建、事件写入及回复流分别对应 doubao:session:create、doubao:session.event:write、doubao:session.event:read。[提交事件](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/session-event/create.md)支持消息和中断，消息内容仅列 text、file 且要求非空文本。[回复流](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/session-event/stream.md)针对单条消息，采用 SSE。
- 唯一音频关键词命中 [文件上传](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/file/create.md) 的 doubao:file:write，返回文件引用。未发现向独立进程授予原生实时媒体会话的声明。CLI 2.43.1 的 ACP promptCapabilities 仍仅见 image。
- 没有依据要求用户为这条路径补开消息或文件权限。若平台日后提供用户身份的实时通话接口，需要另验指定会话、实时媒体和中断。当前桌面个人账号已验证的能力不能自动延伸到开放平台应用。

运行 `.venv/bin/pytest -q tests/test_doubao_{interfaces_probe,voice_trace,omniav_probe,session_probe}.py`，12 项通过。

### 2027-01-02 桌面发行版与独立宿主的调试边界

本机 codesign 只读检查显示 Doubao.app、Doubao Browser.app、Doubao Browser Helper.app 都启用了 Hardened Runtime，未声明 com.apple.security.get-task-allow。未尝试附加到已登录的发行版，也未改变签名或系统保护。安装包未发现 dSYM，libomni_av_c.dylib 未发现内嵌 __DWARF，nm -gU 仍可见 119 个名称以 _omni_ 开头的外部符号。

用 scripts/test_omniav_route.sh 相同方式加 -g 编译本仓库的 route 与 fixture，禁网启动 LLDB 和 route --session。真实随包库的 omni_media_service_create_session 与 omni_media_session_register_audio_recorder 两处断点依次命中，回溯均来自 probe_omniav_route.m 的 testSession。第二处入口即终止本次测试，未开麦或联网。这证明可调试自有宿主内的原生库调用。它没有观测到桌面登录过程，不能据此确认个人账号可授权给独立宿主。

### 2027-01-02 只读 ARM64 反汇编确认启动行为

本次依据本机 2.43.6 的 libomni_av_c.dylib，与 scripts/probe_omniav_offline.py 中的 BUILD 一致。使用 nm -n 和 c++filt 定位 C++ 方法，再用 xcrun llvm-objdump -d --no-show-raw-insn 的 --start-address 和 --stop-address 限定范围。以下地址是该构建的静态虚拟地址，未加载目标库，无需附加调试器。

- C 入口 omni_media_session_start 在 0x2c90d8 检查句柄，0x2c90f4 间接调用内部方法。正常返回后紧接着 0x2c90f8 的 mov w0, #0。空指针分支返回 -1。这个 0 是包装函数写入的，无法反映远端结果。
- AVQuicSessionImpl::start() 的 0x184c20 调用 MediaService::worker，后者的 0x149c80 调用 ThreadPool::enqueue。start 的 lambda 在 0x194d9c 调用 _start()。C 入口经虚表间接分派，仅从包装函数不能断定所有会话都走此实现。
- _start() 有 _startLink、_buildPipelines、_startSession、_startConnectTimeoutTimer 调用点。_onSessionStarted() 是另一段代码，范围 0x17a86c 至 0x17aee0（不含）。其中 0x17ab48 和 0x17ab54 分别调用 startAudioPlayer 和 startAudioRecorder，后续有取消连接计时、记录连接成功、通知状态变化的调用点。另有 __sendCachedAudioFrames 调用点。不能据此断定所有分支都执行或所有提前提交的帧都会缓存。
- 因此要在独立宿主启动前完成路由配置，在核验目标会话及输入设备后才提交真实音频。现有桌面实验的服务端确认先于录音与此一致。此处没有推导个人账号授权方式，也没有用真实凭据连接服务端。

### 2.43.6 的 MMT 预连接与拨号

运行 `python3 scripts/probe_doubao_omniav.py`，本机 biz.pak 的 8700、9823、10019、10954 均打印 `MMT preconnect hover … True`。探针按该版本压缩后的模块名和局部变量匹配，升级后需要人工复核。后三处聊天标题栏语音按钮的 onMouseEnter 引用模块 ina 的导出 N，onClick 另有处理函数。ina 在功能开关启用时请求 voice.mmtAccess.request，并以局部标志避免重复请求。

人工核对 entry-main/main.js，宿主先检查设备上下文、已登录状态和用户一致性。request 触发异步工作后直接返回，未把工作结果交给按钮。preGetMmtAccess 的包装仅取 code，非零时异常由 cQ 记为 voice_call_mmt_preconnect_failed 警告。该路径没有把返回值传给 createSession。由此判断这是已有登录环境中的预连接。无法仅凭这段 JS 排除原生层缓存，也不能断言预连接失败后真实通话一定能成功。此次未调用内部接口或启动通话。

### 申请权限前的核查

[获取授权码](https://open.doubao.com/document/store-app-development/development-configuration/authenticate-and-authorize/get-authorization-code.md) 要求应用先在[开发者后台](https://open.doubao.com/console/applications)的「开发配置 → 权限管理 → API 权限」申请对应 scope。文档把未申请权限时的授权错误列为 20027。本次未发起授权，未实际收到该错误。

[提交事件](https://open.doubao.com/document/uAjLw4CM/ukTMukTMukTM/doubao/agent-v1/session-event/create.md) 的 user.interrupt 针对助手消息，返回被打断的回复快照。这里的用户消息内容类型为 text、file。此接口不证明可以向已有个人语音会话传送实时音频。CLI 的 model list --json 实测返回 20 个模型，字段并集为 id、name、is_default、efforts、default_effort，不能据此判断音频能力。

本次无法查看登录后的应用权限目录。待确认的具体问题是，个人开发者能否在用户授权后从 macOS 后台进程对既有豆包 App 对话发起原生全双工语音，保留音色和语音打断。若支持，需要对应的权限名、适用账号类型、SDK 文档及会话 ID 映射说明。不要在工单或仓库附带个人凭证。

### 正式拨号的宿主依赖与启动顺序

运行 `python3 scripts/probe_doubao_omniav.py`。2.43.6 的 biz.pak 资源 8729（MMT dial）四项、9015（Native engine host）三项标记均命中。以下为本机静态分析，未执行客户端脚本。标记依赖压缩后的符号，换版需人工确认。

- 正式拨号的适配器自己调用 createEngine，取消后迟到的引擎有单独的释放路径。未见它使用悬停请求的返回值。不能从 JS 中两次调用推断底层引擎或缓存一定相互独立。
- 原生分支接受显式提供的桥接对象，否则依赖桌面宿主提供的工厂。浏览器分支的 createSession 会抛出未实现异常。显式桥接参数是依赖传递方式，无法据此认定有独立账号授权入口。
- 准备阶段并行获取媒体服务和会话配置，再创建会话并设置启动参数。上层同时等待 microphoneReady 和可选的业务初始化。适配器在真正调用 start 前等待这组任务并检查是否仍处于活动状态。这里的 Promise 就绪不等同于打开系统麦克风，也不证明已经获得服务端授权。
- 独立宿主应分别记录本地准备、提交启动、服务端 SessionStarted 和会话 ID 核对结果。此前离线实验只能覆盖其中的本地步骤。仍缺允许独立宿主使用个人账号的原生服务连接。

### 显式桥接参数是否用于正式拨号

在 2.43.6 上用同一静态探针复查，资源 8729 的 MMT host selection 四项命中。服务选择处将 MMT 映射到 eh，使用单参数 new d(u)。eh 将未提供的第二参数转交 eu 的第三参数，触发默认依赖 createEngine: D.z。该调用点传入用户标识和包含 backend、providerInjection 的选项，未见 bridge。探针依赖当前构建的代码形态，未执行 JS。对照测试覆盖额外构造参数、显式传入 bridge 和展开其他选项。

人工核对 D 来自 C5z。资源 9015 导出 z 经 A8、L.P 指向引擎工厂 AW。这个工厂支持外部桥接对象，但上述调用会走桌面宿主工厂。宿主连接承载异步请求与事件订阅。事件路由按句柄分发，服务断开时清空分发表并通知引擎。销毁引擎时先尝试清理会话，随后释放引擎、退订并关闭连接。

结论仅限该版本此处的默认调用路径。模拟 JS 层回调最多能验证本地状态机，不能提供宿主连接或服务端确认。这里没有证实账号鉴权在桥接层完成，也没有证实同一账号不能使用其他授权方式。

### 独立加载时的传输依赖

在 macOS 豆包 2.43.6 上运行以下命令。第一条用 nm 检查直接导入，后两条在禁止网络和 Core Audio 服务查找的子进程中检查自身已映射的库。只比较安装包内四个指定组件的路径，不枚举其他进程或用户数据。

```sh
.venv/bin/python scripts/probe_doubao_omniav.py
.venv/bin/python scripts/probe_omniav_offline.py --components
.venv/bin/python scripts/probe_omniav_offline.py --startup-only
```

- OmniAV 从 libDoubaoMMT 直接导入两个传输方法，分别用于预连接和创建传输。MMT 对 libsscronet 有 270 项直接导入，浏览器框架有 61 项。浏览器框架没有直接导入所检查的 OmniAV 网络注入符号。符号统计不能排除动态调用或共享状态。
- 单独加载前四个目标组件均未映射。加载后出现 libomni_av_c、libDoubaoMMT 和 libsscronet，没有 Doubao Browser Framework 主二进制。九组启动测试停止后的快照相同。七组有 startSession，零组有 onSessionStarted。加载成功排除了这些库缺失，不能证明传输已初始化、账号权限已获得或服务端拒绝授权。
- 开放平台应用管理页在本次独立浏览器中要求登录，尚未看到应用权限目录。开发者后台登录只用于核查可申请的权限，与语音服务的账号授权分开判断。

### 对照已登录 CLI 与桌面宿主的语音调用

在本机执行官方 CLI 的 `doubao auth status --verify`，结果为账号已通过验证。此操作只验证 CLI 登录，不代表获得语音授权。下述检查不需要导出登录信息。

```sh
.venv/bin/python scripts/probe_doubao_interfaces.py --runtime --acp
```

CLI 2.43.1 的运行时清单列出 28 个文件，未列出 libomni_av_c.dylib 或 libDoubaoMMT.dylib。三个 JS 入口中只有 entry-moa 命中了 VOICE_CALL 枚举和七项语音配置定义。人工复查其余命中为窗口名称和统计事件等。主程序中的 RTCPeerConnection 字面量位于 blink_objects 分类字符串内，不能单凭该名称认定存在音频通话实现。

| 本机构建 | 语音配置定义 | 疑似读取点 | 引擎调用标记 | 会话调用标记 | 预连接调用标记 |
| --- | ---: | ---: | ---: | ---: | ---: |
| CLI 三个 JS 入口合计 | 7 | 0 | 0 | 0 | 0 |
| 桌面 2.43.6 的 entry-main | 7 | 3 | 3 | 21 | 2 |

数字为源码中匹配的表达式数，包含封装定义内的调用，不是运行次数。只能比较当前版本的命名和打包形式，不能排除动态加载或其他实现。ACP 初始化仍只在 promptCapabilities 声明 image。当前缺少从已验证的 CLI 账号发起原生媒体会话的接口证据，不能把共享配置名当作可调用的语音服务。

### 2027-01-02 联网重放宿主完成个人账号会话

`scripts/probe_omniav_networked.py` 把 saman 日志里的真实会话元数据（quic_config、mmt_config、header）重放进独立宿主，不启动豆包 GUI。首次运行停在 `error_code=201, reason=invalid_node` 且 `aid=0`。反汇编（libomni_av_c，`otool -tV`）确认了 aid 的来源链：

1. `normalizeMmtInitConfig`（0x50778）调用 `Runtime::sharedInstance()`，再取 `getProvider`（this+0x10）。
2. Provider 的 +0x08 槽是 IAppInfoInjection（`crossover_get_order` 即 `[provider+8]`）。Provider::inject 的其余槽位：+0x10 KV、+0x18 Libra、+0x20 网络、+0x28 资源、+0x30 设置、+0x38 埋点、+0x40 AB、+0x48 音频、+0x50 应用状态。
3. IAppInfoInjection vtable（0x5e0588）前两个槽是析构，第 3 个虚函数 `getAppId`（0x2db108）转发宿主结构槽 0 的 `app` getter。其余槽位顺序：getAppName、getAppChannel、getUpdateVersionCode、isDebug（空指针安全返回 false）、isInhouse、getDeviceId、getOSVersion、getDeviceModel、getPPELane（0x48）、isAutoTestChannel（0x68）。
4. 返回字符串经 `stoi(…, 10)` 转成整数 aid，作为 int 参数传给 `adaptMmtConnectConfig`。runtime、injection 或字符串任一为空时 aid=0。

宿主 fixture 此前把应用名 "doubao" 喂给槽 0，`stoi("doubao")=0`，access 选址失败。修复是把 `quic_config.app_id`（"582478"）喂给该槽。`adaptMmtConnectConfig`（0x79680）内部：aid 来自该整数参数，fp_id 硬编码 1289，url 来自 mechanism 的 `mmtDirectUrl()`（为空时退回捆绑资源 `av/domains/mmt_server_domains_prod.json` 的 `direct_url`），channel_path 来自第 5 个参数。真实会话里 `quic_config.app_id` 就是 aid；`mmt_app_id` 是另一个字符串，走 `pre_get_mmt_access`，与 aid 无关。

修复后 createTransport 的参数与真实 saman 日志逐项一致：

```
aid=582478  channel_path=/mmt/doubao/pc  force_direct=false  fp_id=1289  url=frontier-mmt-normal.doubao.com
```

宿主还注入 `ISettingsInjection` 提供真实会话的 mechanism 文档。ABI：impl 是 5 个函数指针的结构体（int/ll/double/bool/string），string getter 签名 `(const char* key, const char* def, std::string* out)`，宿主只对 `flow_av_sdk_mechanism_config` 返回 `OMNIAV_MECHANISM_CONFIG` 环境变量的值。mechanism 契约为 `{"mmt_config": {"client_ab_label": {…}, "server_ab_label": {…}, "bmmt_config": ""}}`——两个 ab label 是 JSON 对象且确实流入传输参数；`bmmt_config` 用真实配置的空字符串，试过各种形状都不影响 aid，因为 aid 只来自 appInfo 槽 0。

运行结果：rc=0，appInfo APP=582478，十个启动阶段全部触发，`onSessionStarted` 命中，状态码走到 `sessionStarted`。`playback_render=False` 属预期——重放只建连，不做语音对话。引擎播放配置键不生效的既有怪癖依旧（引擎固定按 16000/20 构造播放器）。

```sh
.venv/bin/python scripts/probe_omniav_networked.py
```

沙箱提示：探针自身会再起一层 sandbox-exec 子进程，外层也在沙箱里时 `sandbox_apply` 报 EPERM，联网重放需在沙箱外运行；禁网沙箱内另有 CoreAudio render tap 返回 -66680、DNS 失败两个独立限制。
