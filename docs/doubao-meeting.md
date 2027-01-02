# 豆包全双工语音（实验性）

Nemo 通过浏览器 Guest 入会，用 WebSocket 直连[豆包实时语音模型 3.0（Seeduplex）](https://docs.volcengine.com/docs/doubao-voice/end-to-end-real-time-voice-full-duplex-version?lang=zh)。语音由豆包生成，远端混音和回复可同时传输。没有其他语音服务作为后备。当前只接音频。

## 两种账号的用途

- 个人账号登录的豆包 CLI 继续处理原群的文字、历史查询和工具调用。CLI 2.43.1 的 ACP 握手没有声明音频能力。
- 全双工接口需要独立的[火山引擎语音服务 API Key](https://console.volcengine.com/speech/new/setting/apikeys?projectName=default)，可能计费。每次入会建立一个新的语音会话。需要历史信息或操作时，模型可调用 ask_doubao 转交给当前 CLI 会话。语音模型不自动获取整份 CLI 历史，未转交的闲聊也不会进入 CLI。

## 试用

默认关闭。使用当前 Nemo 的 Python 环境安装 `python3 -m pip install -e '.[doubao-voice]'`。需要已登录的豆包 CLI、Node.js、Playwright 和 Chromium。给目标进程配置环境变量 `NEMO_DOUBAO_VOICE=seeduplex` 和 `NEMO_SEEDUPLEX_API_KEY`，按需使用 `NEMO_SEEDUPLEX_VOICE` 指定音色。密钥不要写入仓库或聊天。重启目标 Nemo 后在豆包群明确邀请入会。沿用 Nemo 原有唤醒设置。移除开关并重启即可关闭。

只在可信会议中使用。参会者须同意将会议音频和工具返回内容发送给豆包语音服务。混音不能验证说话者身份，任一参会者都可能触发原有 CLI 权限，尤其注意 bypassPermissions。语音打断会停止当前播报，不撤销已经提交的工具操作。CLI 正忙时不并发执行新的请求。

运行 `python3 -m pytest tests/test_doubao_meeting.py tests/test_doubao_agent.py -q` 测试本地 WebRTC、模拟语音协议与 ACP，不使用线上语音额度。
