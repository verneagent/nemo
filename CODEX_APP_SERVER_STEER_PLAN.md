# Codex App Server 与分支 Steer 实施计划

## 目标

- `--agent codex` 由 Python `CodexCodingAgent` 通过 stdio 直连本机 `codex app-server`。移除 Codex 的 Node sidecar、npm 安装路径和打包文件。
- Codex 主聊天、Codex `/fork` 和 Claude Agent SDK `/fork` 都支持在当前回合中追加指令。Claude 主聊天继续使用现有 Steer 机制。
- 支持继承上下文的 fork、`--fresh` 和 `--isolated`。本计划将 `/consult` 保留为逐轮排队，沿用现有只读分支的消息行为。

| 场景 | 普通追问到达时的行为 |
| --- | --- |
| Codex 主聊天或 `/fork` | 到达工具边界后，通过 App Server 将追问交给当前回合 |
| Claude Agent SDK 主聊天或 `/fork` | 到达工具边界后，通过现有 SDK `steer()` 将追问交给当前回合 |
| 回合在工具边界前结束，或后端确认当前回合无法接收追问 | 将追问作为原会话的下一轮，保持队列顺序 |
| `/esc <text>` | 中断命令发出时的那一轮，再把 `<text>` 作为同一会话的下一条消息 |

## 1. 迁移 Codex 回合执行

实现在 [Codex 适配器](nemo/codex_agent.py) 和适配器内部的 App Server 传输层。继续使用 `CodingAgent` 和现有 `TurnEvent` 向上报告状态。首版沿用每轮一个子进程的生命周期，使用持久化的 Codex thread ID 恢复对话。每一轮从 `initialize` 到终态都使用同一条连接。

1. 统一 Codex 可执行文件解析。回合执行、配置读取、模型目录和版本检查都使用同一个 PATH 上的 `codex`。以当前已安装的 0.180.0 作为首个协议验证基线。用测过的协议能力确定兼容范围，遇到缺失方法时给出针对本机 Codex 的升级提示。
2. 启动 `codex app-server --listen stdio://`，完成 `initialize` 和 `initialized`。使用单一 stdout 读取任务按 JSON-RPC 请求 ID 分发响应，按 thread ID 和 turn ID 路由通知。允许请求响应、后端通知和服务端请求交错到达。卡片 I/O 与读取解耦，避免卡片更新阻塞 `steer` 或 `interrupt` 的响应。为关闭、EOF 和超时清理未完成的请求与子进程。
3. 新会话发 `thread/start`，已有会话发 `thread/resume`，再发 `turn/start`。保留会话 ID 持久化、旧 rollout 恢复、确认恢复目标缺失后的新会话回退，以及 fork 的私有 rollout 和自己的 worktree。继续传递 preset endpoint 及认证、模型 override、effort、工作目录和现有 sandbox / approval policy。默认模型由 Codex 选择。用本地模拟 endpoint 验证自定义域名和 API key 确实生效，并分别验证默认 fork、`--isolated` 和 `/consult` 的有效权限。
4. 将 `item/started` 和 `item/completed` 映射到现有工具进度、思考和回答事件。工具开始时就报告工具边界，使正在执行首个长工具的回合也能收到追问。`thread/tokenUsage/updated` 提供用量，沿用按轮统计与恢复后的累计基线。按 `turn/completed` 的状态结束回合，保留错误和恢复提示。后端自动重试限于能够确认原请求尚未产生可见进度或副作用的失败。
5. `interrupt()` 对当前 `threadId` 和 `turnId` 发 `turn/interrupt`，读到该轮终态后正常回收连接。传输失效时有界清理子进程，下轮继续恢复原对话。将中断、回合失败和 daemon 取消分别处理。

协议字段和事件取自官方 App Server 文档及本机 0.180.0 生成的 JSON schema。[Codex App Server 协议](https://developers.openai.com/codex/app-server)

## 2. 接入 Codex 主聊天 Steer

- 在适配器实现 `supports_steering()` 和 `steer()`，沿用 [主聊天的路由和反应](nemo/agent.py)。捕获活跃的 thread、turn 和连接，向同一连接发送 `turn/steer`，携带 `threadId`、`expectedTurnId` 和文本输入。`turn/start` 尚未建立有效 turn ID、该轮正在停止或后端确认它已经结束时，把追问交还给正常排队路径。
- 区分 RPC 已接受、输入已记录和结果未知。0.180.0 schema 有 `clientUserMessageId`，`userMessage` 有 `clientId`。先验证服务端是否会在实时事件或恢复后回报这个 ID。若能可靠关联，为每条追问保留稳定 ID，覆盖同文连发和响应丢失。RPC ID 用于配对响应，消息 ID 用于识别输入。
- 收到明确的未接收结果时，撤回 `Get` 并将原消息排回一次。接受之后仍用回合通知或会话记录核对是否消费。断线后若无法确认，则在原线程告知用户该消息的状态尚未确认，保留可排查的消息 ID，并避免自动重发。按现有 Stop 语义处理已送出但尚未消费的 Steer，避免 Stop 后由这批消息自动拉起新回合。

## 3. 接入 Claude 和 Codex 的 fork Steer

- [ForkManager](nemo/fork.py) 负责分支内的投递决策。`agent.py` 继续按 Lark `thread_id` 转发普通消息和命令。仅为支持 Steer 的可写分支启用注入。保留 fork 的回合锁，以 `active_seq` 标识投递目标，在异步调用前校验目标和停止状态，并在旧轮的投递结果归属明确后才让下一轮使用该分支 agent。这样晚到的投递和 `/esc` 都只作用于原先选中的一轮。
- 复用主聊天的工具边界策略。纯文本阶段收到的追问先等待。该轮进入工具阶段后按顺序尝试 Steer，整轮只有文本则按到达顺序进入分支队列。命令仍按分支命令规则处理，`/esc <text>` 明确走排队路径，watch 唤醒仍走独立回合。`/clear`、`/fork close` 和 Stop 要与投递协调，防止消息在分支重置或关闭后落入新的上下文。
- Claude 从分支自身的 `ClaudeCodingAgent` 调用既有的 `steer()` 和 `unconsumed_steers()`。SDK 读写继续放在该分支的 SDK loop。沿用 `ResultLedger` 和续轮 drain，以分支 transcript 验证消费。一次折叠和一次独立续轮都要读到正确终态，下一条普通消息应得到自己的答案。[Claude Steer 实现](nemo/claude_agent.py) · [SDK 客户端与结果管理](nemo/sdk_thread.py) · [Claude 回合读取](nemo/claude_turn.py)
- 分支追问沿用 `OneSecond`，接受后切到 `Get`，确认未消费则撤回并排回原分支。排队后开始的新回合沿用 `THINKING`。处理并发追问时，最新待处理消息拥有 `OneSecond`，旧消息的投递结果只更新自己的反应。
- 在发起 Steer 时记录已完整输出的答案，在确认接收后将其作为本轮正文候选。复用主聊天对 Done 正文 `body_segments` 的做法，让 Claude 续轮产生的两段完整答案都出现在同一轮 Done 正文，保持顺序并去重。Codex 的回答仍按同一回合的事件归属。保留分支 CardKit rollover、线程锚点和卡片失败后的线程文本回退，文本回退也带齐正文。

## 4. 移除 Codex sidecar 和迁移运维入口

- 删除 `nemo/codex_sidecar/` 的源码、依赖定义及锁文件，清理 [pyproject.toml](pyproject.toml) 的 Codex sidecar 打包声明、适配器的 `node`／`npm` 检查和安装代码，以及仅覆盖旧 SDK 封装的测试。同步维护 [README.md](README.md) 和 [AGENTS.md](AGENTS.md) 中的启动、恢复和分支说明。OpenCode 的运行和打包继续使用它自己的 sidecar。
- 将 [版本命令](nemo/commands.py) 和 [升级检查](nemo/codex_upgrade.py) 转为检查实际运行的 Codex CLI 及 App Server 协议能力。移除 SDK pin、node_modules 漂移检查和 npm 修复指引。模型目录、错误提示和 `/upgrade check` 都应指向当前运行的 Codex。

## 5. 实施顺序与验收

1. 用本机 Codex 和本地模拟 endpoint 做协议探针，确认请求与通知顺序、Steer 消费标识、正常中断、旧会话 resume 和隔离目录权限。随后替换 Codex 的回合执行和主聊天 Steer，完成 sidecar 与相关打包清理。
2. 在 `ForkManager` 接入通用的分支投递逻辑。先用已有 Claude SDK 路径验证注入、续轮和排队回退，再让 Codex 通过同一分支路径发 App Server 请求。
3. 跑回归和真实回合验证，完成后再交付迁移。

| 验证层 | 验收用例 |
| --- | --- |
| Codex 协议与回合 | 假 App Server 交错发 RPC 响应和通知，覆盖新会话、旧会话恢复、工具开始、成功完成、中断、EOF、超过默认管道缓冲的长事件，以及按轮用量。覆盖 Steer 被接受、明确拒绝、回执丢失、原轮已经结束和同文连续两条。新一轮收到自己的回答。 |
| 分支路由与卡片 | 两个 fork 和主聊天并发时，追问、Stop、反应和卡片各归原线程。覆盖纯文本阶段排队、到达工具边界后注入、拒绝后排队一次、`/esc <text>`、`/clear`、`/fork close`、watch 唤醒以及等待中的反应。Claude 分别验证折叠和独立续轮，Done 正文保留两段回答，之后的普通回合继续正常。 |
| 现有测试与打包 | 更新并运行 `tests/test_codex_agent.py`、`tests/test_codex_upgrade.py`、`tests/test_agent.py`、`tests/test_fork.py`、`tests/test_turn.py`、`tests/test_sdk_thread.py`、`tests/test_commands.py` 和 `tests/test_sidecar_packaging.py`。检查 wheel 内容，并在无 Node/npm 的环境中用 PATH 上的 Codex 启动和恢复一轮。 |
| 真机回合 | 在测试聊天里分别验证 Codex 主聊天、Codex fork 和 Claude fork。发起长工具任务，任务仍在执行时追加一个可观测的要求，确认同一活跃回合按它继续处理。检查 Done、下一轮会话上下文、默认 fork 和 `--isolated` 的工作目录，以及 `/consult` 的队列行为。 |
