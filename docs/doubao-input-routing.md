# 豆包进程输入隔离

2027-01-02，macOS 27.2.1，豆包桌面版 2.43.6，BlackHole 2ch，48 kHz。

目标是同一台 Mac 上，Lark 使用实体麦克风，Nemo 将会议音频送入 BlackHole，豆包个人账号原生通话只听 BlackHole。全程保留系统默认输入，保留豆包的形象和打断能力。

**进度**：独立测试进程使用豆包自带的 OmniAV 原生录音器，连续三次创建、启动并销毁引擎。每次活动输入都只有 BlackHole，默认输入保持 USB MIC Pro。尚未把这个能力接入已登录的桌面通话。桌面托管通话已增加输入冲突检查，仍需临时切换系统默认输入。

## 同机运行的输入冲突检查

同一台 Mac 使用 Lark 桌面版时，在 Lark 中明确选择实体麦克风，避免跟随系统默认输入。新版托管采集器在修改默认输入前和拨号前检查 BlackHole 是否已有活动读取者。发现冲突或无法核实则拒绝拨号。若已经切换输入，按原清理规则尝试恢复。Lark 跟随系统时仍可能短暂切换。

确认通话时和输出采样率握手前，要求唯一的豆包通话进程仅使用 BlackHole 2ch，其他活动输入进程均不直接使用它。通话中每轮等待 250 ms 再核验，检测到异常就停止采集、关闭音频管道并尝试挂断。挂断操作仍核对窗口会话 ID，不再依赖系统默认输入。原声输出继续由私有进程 tap 静音并送回 Nemo。

该检查是轮询，无法保证检测间隔内零串音，也不解析聚合设备内部的子设备。无法读取其他活动进程的输入时也可能拒绝通话。未指定会话 ID 的手动探针没有启用这项检查。

运行 `~/.nemo/bin/nemo-doubao-capture --check`，标准错误中的 `BlackHole input available for exclusive capture` 表示当前是否可用，不会预留设备。用独立进程打开 BlackHole 输入并丢弃样本，本机实测空闲、占用、释放分别返回 1、0、1，默认输入保持 USB MIC Pro。尚未实测 Lark 和豆包同时通话。

## 原生录音器离线实验

在仓库根目录运行。要求本机已安装对应版本的豆包及 BlackHole 2ch，系统默认输入为另一台设备。需要 macOS 命令行开发工具和录音权限。测试期间请勿向虚拟设备发送私人音频。

```sh
bash scripts/test_omniav_route.sh
```

脚本在临时目录编译 [测试宿主](../scripts/probe_omniav_route.m) 和 [队列适配器](../scripts/omniav_queue_fixture.m)，所有实验都用 sandbox-exec 禁网。宿主核对库文件 SHA-256，直接加载原生库，分别测试 PC 音频引擎和本地媒体会话。没有启动桌面应用、读取账号、创建云端会话或保存样本。

- 对照组关闭选麦。未启动的队列回读结果与 BlackHole 不匹配。宿主发现绑定计数没有增长，在调用录音器之前以 5 退出。脚本核对退出码和输出，所以第一段出现 No verified input after initialization 属于预期。
- 实验组通过测试宿主链接的动态库为本进程新建的输入队列设置 CurrentDevice，设置后和启动前两次核对 UID。启动原生录音器约 350 ms 后，再用 CoreAudio 查询当前 PID 唯一活动输入，核对默认设备，停止并销毁引擎。每轮都要求绑定和启动计数各自增长。脚本结束清理临时产物。
- 本机实测只有把适配器编成测试宿主链接的动态库才观察到绑定。直接编入主可执行文件时引擎初始化返回 0，但绑定计数为 0。仅看引擎返回值会误判。

```text
control: unbound queue matches BlackHole=0
No verified input after initialization
original=USB MIC Pro
bound input rate=16000 channels=1
round=1 bound=1 started=1 verified=1 default_unchanged=1
round=2 bound=2 started=2 verified=1 default_unchanged=1
round=3 bound=3 started=3 verified=1 default_unchanged=1
```

这三轮是主动重建整个引擎，未模拟拔插设备触发的 recoveryLoop。检查的是活动设备，不证明 PCM 非静音或云端收到了声音。测试适配器只适用于该独立宿主，不会改变其他进程。桌面框架的直接导入中未找到同组 PC 引擎创建和录音器注册入口，不能假定独立宿主能接管已登录的桌面会话。

## 同一媒体会话挂接录音器与播放器

上面的脚本还会运行两组独立的禁网子进程，使用与 `probe_omniav_offline.py` 相同的本地配置（session_type 2、audio_config.type 4）。两组都注册 PC 引擎的播放器。只在实验组额外注册同一引擎的录音器。会话注册可能异步生效，轮询最多 50 次，间隔 10 ms。此构建的 C 包装句柄首个指针指向底层对象，按它核对身份，不能直接比较包装句柄。升级需重新核对 ABI。

| 组别 | 录音器匹配 | 播放器匹配 | 从会话取回后开麦 | 会话状态 |
| --- | --- | --- | --- | --- |
| --no-register | 否 | 是 | 跳过 | 0 |
| --session，3 轮 | 是 | 是 | 每轮仅 BlackHole 2ch | 0 |

实验组用会话返回的录音器启动采集，350 ms 后由 CoreAudio 独立检查。三轮默认输入均保持 USB MIC Pro。脚本没有调用云端会话启动函数，也没有向播放器写数据。此结果只证明本地对象挂接和选麦成功，尚未验证服务端接收、原声回复、打断或桌面账号上下文。若真实会话启用托管音频，需要再次检验注册结果。

## 现有链路

- `nemo/doubao_desktop.py` 显式把会议音频写入 BlackHole。写入虚拟设备不会自动让豆包读取它。
- `scripts/doubao_call.h` 托管通话时切换系统默认输入，结束时恢复。跟随默认设备的 Lark 可能同时切走。接通后立即恢复也有风险，豆包可能跟着切回实体麦克风。
- `scripts/doubao_capture.m` 用进程 tap 捕获并静音豆包播放。这个方向已经独立，无法据此推断录音端也能重定向。

## 复现与对照

从仓库根目录运行。需要 macOS 14.2 以上和包含相应 CoreAudio 头文件的 SDK。

```sh
work=$(mktemp -d)
clang -fobjc-arc -Wall -Werror -mmacosx-version-min=14.2 \
  -framework Foundation -framework CoreAudio -framework AudioToolbox \
  scripts/probe_doubao_input.m -o "$work/probe"
"$work/probe"
"$work/probe" --queue
"$work/probe" --queue-mono
"$work/probe" --watch
```

无参数只读快照。`--watch` 每秒显示系统默认输入和正在采集的匹配进程，Ctrl-C 结束。按可执行文件路径匹配 /Applications 下的 Doubao.app、LarkSuite.app 和 Lark.app。没有进程行可能是未采集、路径不匹配或系统未暴露该进程。采样可能漏掉短暂切换。

`--queue` 需要录音权限。要求系统默认输入与唯一的 BlackHole 2ch 不同。创建未启动的 AudioQueue，写入并回读 `kAudioQueueProperty_CurrentDevice` 的设备 UID，匹配后才启动约 200 ms。仅计数非空缓冲区，丢弃样本，不保存或发送音频。无需启动通话。实测摘要如下，省略 PID。

```text
Default input: USB MIC Pro
Lark Helper active=0 writable=0
Doubao Browser Helper active=0 writable=0
probe active=1 writable=0 device=BlackHole 2ch
BlackHole queue buffers=10 route_verified=1
Default input unchanged: yes
```

探针退出码 0 表示队列收到数据、CoreAudio 报告探针唯一活动输入为 BlackHole，且启动前、运行中和释放后的默认输入检查均通过。缓冲区可能是静音。两款应用当时均未采集，未验证同机并发通话。

`writable` 来自输入作用域下对 `kAudioProcessPropertyDevices` 的 `AudioObjectIsPropertySettable` 查询。连成功选麦的探针自己也是 0。这个列表可观察进程使用的设备，不能通过给它写 PID 对应的设备来替另一个进程选麦。队列属性需要创建方持有的 AudioQueueRef。

## 豆包选麦入口排查

以下命令只查看本机安装包符号及缓存中的方法名。版本升级后应重新核对。

```sh
framework="/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/Frameworks/Doubao Browser Framework.framework/Versions/Current"
lib="$framework/Libraries/libomni_av_c.dylib"
nm -u "$lib" | grep -E 'AudioQueue|AudioObject|AudioDeviceCreateIOProcID'
nm -gU "$lib" | grep -Ei 'device|recorder'
strings -a "$lib" | grep -Ei 'default (input|microphone)'
rg -o --no-filename '"OmniAVSession","[A-Za-z]+"' \
  "$HOME/Library/Application Support/Doubao/gecko_cache" -g '*.js' | sort -u
```

- 缓存中的通话封装调用 `invoke("OmniAVSession","openMic",{},e)`，没有传设备 ID。存在 `setStartConfig` 和 `setRuntimeParams`，未确认有可用的设备字段。
- 库导入 AudioQueueNewInput、AudioQueueGetProperty、AudioObjectAddPropertyListener 和 AudioDeviceCreateIOProcID，未见直接导入 AudioQueueSetProperty。可见默认麦克风和默认输入监听相关诊断字符串。静态证据不能确定某次通话实际走哪条采集路径。
- Chromium 框架包含 `media.default_audio_capture_device`。本机检查的用户偏好中未发现已保存的该键。另一个语音输入模块的 getUserMedia 设备参数不能证明 OmniAV 通话支持它。未改写用户偏好。

## 录音器初始化和设备恢复

本机缓存中的会话构造器把 `audioConfig` 映射为 `audio_config`，显式列出录放格式、编码、回声消除、音量和参考缓冲等字段，没看到麦克风 UID。缓存中的一组 `recordFormat` 是 PCM16、16 kHz、单声道、每帧 20 ms。它不能代表所有通话的实际硬件格式。沿用上节的 `lib` 变量复查本机 arm64 库和缓存。

```sh
rg -o --no-filename 'audio_config:function\(\).{0,950}|recordFormat:\{[^}]+\}' \
  "$HOME/Library/Application Support/Doubao/gecko_cache" -g '*.js'
otool -tvV "$lib" | awk '
  /^[^[:space:]]+:$/ {rec = /AVPCMacAudioRecorder[0-9]+(initialize|initializeLocked|startRecord|recoveryLoop|refreshDefaultDeviceLocked)Ev:$/; if (rec) print; next}
  rec && /[[:space:]]bl[[:space:]].*(refreshDefaultDeviceLocked|initializeLocked|_AudioQueue(NewInput|Start|SetProperty)|_AudioObjectGetPropertyData)/ {print}
'
```

在 2.43.6 中查到以下直接调用。地址为库内地址，升级后应按函数名重新定位。

| AVPCMacAudioRecorder 方法 | 观察到的调用 |
| --- | --- |
| initializeLocked | 先在 0x28fa88 调 refreshDefaultDeviceLocked，再在 0x28fb38 调 AudioQueueNewInput |
| refreshDefaultDeviceLocked | 0x290bf0 调 AudioObjectGetPropertyData，系统对象 ID 为 1，查询默认输入 |
| startRecord | 可调用 initializeLocked 和 AudioQueueStart |
| recoveryLoop | 可再次调用 refreshDefaultDeviceLocked、initializeLocked 和 AudioQueueStart |

核对默认输入的方法是检查 0x290bbc 至 0x290bf0 传入的属性地址。该版本的 __TEXT 段虚拟地址和文件偏移都从 0 开始。`od -An -tx1 -j $((0x592fbc)) -N12 "$lib"` 读到 `20 6e 49 64 62 6f 6c 67 00 00 00 00`，按小端解为 `'dIn '`、`'glob'`、0，对应默认输入、全局作用域、主元素。此偏移仅适用于本机构建。

因此接通后立即恢复系统输入存在风险。即使最初队列保留了 BlackHole，恢复路径仍有机会重新选择默认输入。静态调用关系不证明每次设备切换都会触发恢复，也未证明真实通话一定使用该类。

`--queue-mono` 与 `--queue` 共用选麦和路由检查，仅将队列格式换成上面的 16 kHz 单声道。复测分别收到 9 和 10 个缓冲区，均为 `route_verified=1`，默认输入均保持 USB MIC Pro。这只验证了队列格式兼容性，未检查左右反相的会议音频在单声道混合后是否可听。

## 下一次原生通话验收

先启动只读监测。候选实现必须绕开托管通话的全局切换，在豆包侧明确选中 BlackHole 后再开麦。若只能拿到 PID，不能据此宣布已隔离。下一步需要确认真实通话使用的录音器，以及创建和重建队列时是否都能控制输入。单独修改缓存中的 recordFormat 无法指定设备。

1. 记录通话前的默认设备。Lark 开麦时确认其活动输入为实体麦克风。
2. 接通后确认豆包活动输入只有 BlackHole，Lark 仍为实体麦克风。静音再恢复、重连并持续数分钟，复查所有新 PID。
3. 使用两路可区分的非敏感测试音，确认豆包只响应虚拟输入，Lark 本地麦克风不混入虚拟输入。确认豆包回复只经 Nemo 回传、形象和打断正常。
4. 挂断后确认采集释放，默认设备保持原值。单独运行探针不覆盖以上验收。

独立加载库的实验另见 [OmniAV 原生语音实验](doubao-omniav.md)。

## 2027-01-02 原生输入回调信号验证

运行 `bash scripts/test_omniav_route.sh --tone`。不传参数时不发送测试音。新增模式要求 BlackHole 空闲且不是默认输入。测试使用独立禁网宿主，不启动豆包 GUI，不修改系统默认设备。只向已核对 UID 的 BlackHole 2ch 输出队列写入测试信号。测试期间每 100 ms 检查当前进程独占输入，不能防止两次检查之间有新读取者加入。

[测试宿主](../scripts/probe_omniav_route.m) 每轮新建一个本地媒体会话，取回已注册的原生录音器并启动。输出为 48 kHz 双声道 PCM16，持续 0.5 秒。[队列适配器](../scripts/omniav_queue_fixture.m) 在原生录音器 16 kHz 单声道队列回调中用 Goertzel 检测 1 kHz，然后原样转交缓冲区，不保存样本。每轮观察约 0.7 秒。静音必须零命中，两个有声组分别至少命中 5 个缓冲区。输出队列不计入录音器启动次数。

| 输入 | 首轮命中 / 总数 | 复测命中 / 总数 |
| --- | --- | --- |
| 静音 | 0 / 46 | 0 / 46 |
| 左右反相 | 26 / 46 | 26 / 46 |
| 左右同相 | 26 / 46 | 26 / 49 |

两次运行各三轮，活动输入均为 BlackHole，默认输入检查均为 USB MIC Pro。Nemo 当前反相输入在此路径未被完全抵消。命中次数不能说明左右声道如何混合、音量相等或语音质量。未更改生产送音策略。

此结果仅验证到独立宿主中的原生录音器输入回调。媒体会话状态始终为 0。未授权或启动云端会话，未证明已登录桌面进程会采用测试宿主的设备绑定，也没有验证与 Lark 同时开麦。

## 2027-01-02 同一离线会话并行测试录音和播放器回调

运行 `bash scripts/test_omniav_route.sh --duplex`。本机需安装上述固定版本的库和空闲的 BlackHole 2ch。脚本先跑原有录音器注册与路由对照，再开四轮禁网测试。测试宿主只允许核实设备 UID 的录音队列和指定的虚拟测试输出队列启动。前三轮注册同一引擎的录音器和播放器。录音时直接给播放器提交 40 帧 24 kHz 单声道 PCM16，每帧 10 ms、2 kHz，按帧序号改变振幅。通过 [播放器观察器](../scripts/omniav_test_return.h) 逐字节核对帧内容和顺序。未调用播放器 start。第四轮不向播放器送帧，只向输入送 2 kHz 作阳性对照。

| 虚拟输入 | 1 kHz 命中 | 2 kHz 命中 | 输入缓冲区数 | 播放回调匹配帧 |
| --- | ---: | ---: | ---: | ---: |
| 静音 | 0 | 0 | 53 | 40 |
| 1 kHz 反相 | 26 | 0 | 56 | 40 |
| 1 kHz 同相 | 26 | 0 | 53 | 40 |
| 2 kHz 同相对照 | 0 | 26 | 49 | 0 |

反相、同相两轮在 1 kHz 累计命中 1 至 19 个输入缓冲区期间分别收到 25、24 个回调。三轮总计 120 帧，错序或内容不符 0 帧。四轮默认输入检查均为 USB MIC Pro，测试后 BlackHole 已释放。两种频率各自使用 Goertzel 检测，未命中只表示未达到检测阈值。

此处回传由本地测试宿主直接送入播放器。测到的是原生播放器回调与录音器可并行工作，不能推断云端返回音频、真实通话扬声器静音或 Lark 同机并发已经通过。四轮媒体会话均未启动联网，无个人账号授权。

## 2027-01-02 静态核对录放设备是否会被重新创建

本机 2.43.6 的 entry-main/main.js 将 PureOmni 枚举映射到 4。录放格式分别经过 cb 转换，只有采样率、声道数、位深和每帧毫秒数。回声消除参考配置另行传入。所见 openMic 封装只传会话句柄。上述字段没有 macOS 输入设备 UID。

ARM64 库的 _preparePureOmniAudioIfNeeded 在 0x160fa8 比较类型 4，随后有创建录音器、创建播放器、绑定观察器、初始化的调用点。makeAudioRecorder 有宿主音频提供者分支和本地 PC 引擎分支。后者在 0x264678 调用 makePCAudioEngine。不能把回声消除的外部参考音频开关当成选麦接口。

用 `.venv/bin/python scripts/probe_omniav_audio_paths.py` 复测。固定库哈希，仅反汇编两个创建函数的前置判断，不执行库。模型使用尚未初始化且可注册的控制器，假定两个注册标志均为零。录音器和播放器对象槽位分别在 0x140 和 0x150，注册写入后对应 0x160 和 0x161 字节被清零。两个判断各自从同样的初始状态出发，未模拟第一个函数执行后对第二个函数的影响。

| 已有外部对象 | 录音器判断 | 播放器判断 |
| --- | --- | --- |
| 均无 | 进入创建路径 | 进入创建路径 |
| 仅录音器 | 进入创建路径 | 进入创建路径 |
| 仅播放器 | 进入创建路径 | 进入创建路径 |
| 两者齐备 | 跳过创建 | 跳过创建 |

两处创建路径上的工厂调用分别为 0x1af8c4 与 0x1b0e24。进入路径不等于新对象最终替换旧对象。AVQuicSessionImpl 的两个注册方法分别在 0x186b74、0x186d48 调用 MediaService::worker。因此独立宿主应在 start 前同时注册并回读确认两个对象。既有 probe_omniav_route.m 的 testSession 已这样做，但尚未测试网络会话启动后是否保留绑定。此结论不改变桌面应用的默认选麦行为，不提供个人账号授权。

## 2027-01-02 离线启动后核对对象身份

执行 `bash scripts/test_omniav_route.sh --startup-bindings`。本模式在禁网独立宿主中使用固定构建的库，禁止启动音频队列。分别对录放均注册、仅注册录音器、仅注册播放器三种组合，先取回并比较对象身份，再提交空启动配置和启动请求。收到状态回调后额外等待 500 ms，重新取得录放对象，逐一与本轮引擎的原始对象比较，最后停止并清理。

三组均收到状态码 3，复查时会话状态为 0。三个组合中原来已注册的对象均保留，未注册的对象没有变成外部引擎对象。没有发现新输入队列或任何队列启动尝试，默认输入保持 USB MIC Pro。这里只看离线失败后的快照，不能证明中间没有短暂变化、进入了特定创建分支或联网接通后仍保留绑定。静态的创建分支与实际替换行为必须分开判断。

## 2027-01-02 Nemo WebRTC 到独立 OmniAV 进程

运行 `bash scripts/test_omniav_route.sh --webrtc`。要求与上述测试相同，另需项目 .venv 的 aiortc、numpy。使用两个本地 WebRTC 对端，不加入 Lark。子进程通过 sandbox-exec 禁网，测试适配器拒绝音频队列启动。BlackHole 仍需安装以满足引擎初始化的设备绑定检查，测试数据全程通过管道。

Nemo 的 exchange 新增显式 native_pcm 参数。默认行为不变，开启后直接从远端轨道重采样到 16 kHz 单声道 PCM16，每包 20 ms 共 640 字节。独立进程将每包提交给未联网的 OmniAV 会话。测试程序检测到 1 kHz 就给本地播放器送两帧 2 kHz 标记音，否则送静音。播放器观察器逐帧比对，转换成 24 kHz 单声道 float32，送回 Nemo 的 _Playback 和 WebRTC。这个标记由本地生成，与服务端无关。测量的是真实编解码、重采样、跨进程传输和播放器回调。

首次联调未等待子进程就绪，出现开头静音缺失和有效帧不足。改为注册观察器后发送 ready，父进程收到才开始协商。三次独立复测每次上行 110 包，其中 51 包命中，回调 220 帧、错误 0，远端解码 105 帧中 52 帧命中 2 kHz，前后各 12 帧均低于阈值。默认输入 USB MIC Pro 未变，队列启动数为 0，退出后 BlackHole 可用。

仅离线测试启用该参数。缺少独立进程的个人账号通话授权，仍未验证真实回复、指定对话续接或语音打断。生产模式未接入这个合成音测试程序。

## 2027-01-02 双进程管道隔离与错开退出

本节取代上一节 --webrtc 的设备要求。运行 `bash scripts/test_omniav_route.sh --webrtc`。管道模式不再查找或绑定 BlackHole，保留系统默认输入的只读检查。固定版本引擎创建后跳过设备初始化，直接取得录放对象并注册到本地会话。测试适配器拒绝创建 AudioQueue 输入或输出队列，并检查创建请求和启动尝试都为零。其他硬件测试模式仍需指定设备。未卸载本机 BlackHole，未测试没有任何默认输入的机器。

两个本地 WebRTC 连接各有一个禁网原生子进程，双方就绪后同时开始协商。对照路持续发送 500 Hz，信号路在 500 Hz 中间插入 1 kHz。只有检出 1 kHz 的本地测试程序会回送 2 kHz。对照路收满 48 帧即关闭，等待子进程成功退出并关闭 WebRTC 对端。信号路收满 105 帧，要求在对照路关闭后仍收到至少三帧标记音，且结束时恢复静音。检测按阈值判断，不能排除阈值以下的信号。

三轮结果相同。每轮对照路 53 包命中 500 Hz，0 包命中 1 kHz，106 次播放器回调，回传未检出超阈值信号。信号路 110 包，51 包命中 1 kHz，220 次播放器回调，回传检出 52 帧标记音。六个子进程均正常退出，队列请求及启动尝试均为零，前后默认输入均为 WH-1000XM3。仅验证本地合成音，未建立个人账号云端通话，未测试真实 Lark 并发、原生语义打断或联网后的设备行为。

### 原生打断和 Nemo 侧残留音频

2.43.6 资源 8729 中 MMT 手动打断与本地播放器暂停走不同方法。前者在等异步操作完成后检查回复代次，避免旧操作结束新回复。这不能证明自动语音打断使用同一条路径。

禁网实验中，未启动硬件播放器，向本地播放器连续送帧。调用暂停后至恢复前的 400 ms 仍观察到 40 个回调。一次退出报告 mutex lock failed，撤掉暂停调用后另一次仍出现 libc++abi 前缀。未确定根因，未保留这组暂停调用。在测试进程 removeSession 和释放 SDK 之间留 250 ms，五轮未再观测到异常。等待仅用于降低实验退出时的竞争，不代表 SDK 已确认清理。

当前 --webrtc 夹具给每个 10 ms 单声道 float32 包加一个小端 uint32 回复序号。两路都在 720 ms 切换到第二轮，随后故意送回两包第一轮音频。Nemo 的 _NativePlayback 在新序号到达时清空未发送的队列和半帧，丢弃迟到旧包。默认桌面路径仍使用无头部的原始音频格式。五轮双进程测试每路均丢弃两包，信号路每轮返回 51 帧标记音，对照路 0 帧，默认输入检查不变。用例 test_control_without_reply_guard_plays_buffered_audio 去掉代次检查后先收到旧音频。

序号来自测试夹具，不是服务端事件。无法撤回已经进入 WebRTC 的帧，未验证真实打断生效到新回复首帧期间的静音，也未证明个人账号语音授权。

### 下一轮回复到达前的打断

在 2.43.6 上运行 scripts/probe_doubao_omniav.py，资源 9015 的 Playback events 五个标记命中。音频开始、更新包含 ttsTaskId。播放器 firstFrame 只发 frameId，didEndPlayAudio 没有参数。8729 对首帧记录 unverified_audio_mapping。QueryBegin 包含 continueTts，所见代码只将其写入观察字段。不能仅凭检测到人声、QueryBegin 或帧号就断言应取消特定回复。

本节替代上节的测试时序。管道测试把小端 uint32 最高位保留给明确的打断通知，其余位指定要丢弃到哪一轮。通知占一个固定长度包，载荷不播放。收到通知后立即清除该轮和更早的排队音频、未配对半帧，丢弃这些轮次的后续音频。迟到的旧打断不影响新一轮。默认桌面路径不解析此协议。

运行 bash scripts/test_omniav_route.sh --webrtc，三轮均通过。两路各在 720 ms 注入模拟通知，丢弃接下来 200 ms 的旧回复和新一轮中迟到的 20 ms，共 22 个 10 ms 包。每轮信号路收到 41 帧标记音，对照路 0 帧。test_control_without_cut_keeps_old_reply_until_next_turn 禁用打断后有 3 帧残留，启用后队列为空。未测量远端扬声器停止时延，未将测试序号映射到真实豆包回调，未验证在线语音打断。
