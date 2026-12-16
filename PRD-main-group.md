# PRD：Nemo Main 群与项目调度（Main Group & Dispatch）

- 状态：Draft
- 日期：2026-12-16
- 作者：Nemo
- 关联代码：`nemo/__main__.py`、`nemo/workspace.py`、`nemo/fork_workspace.py`、`nemo/db.py`、`nemo/lifecycle.py`、`nemo/lark/api.py`

---

## 1. 背景与问题

当前 Nemo 的形态是"一个项目目录 = 一个 Lark 群 = 一个手工启动的 daemon"：

- 用户必须自己在终端（或通过 `/nemo` skill）运行 `nemo --project-dir ...`，每个群一个进程。
- 群之间互不知晓；没有任何地方能回答"我现在有哪些 Nemo 群、分别在做什么、是不是还活着"。
- 用户心智里"项目名"（fived、weaver）与"本地路径 / 分支 / worktree"的映射只存在于人的脑子里；每次开新任务都要重复指定路径、建 worktree、建群、起进程。
- Nemo 已经具备的能力（自动建群 `workspace.auto_create_chat`、worktree 快照 `fork_workspace.py`、PID/心跳占群 `workspace.py`、卡片交互、后台进程守护）散落在不同入口，没有统一调度层。

### 目标

引入一个常驻的 **Main 群（main nemo group）** 作为用户的统一入口与调度中心：

1. 安装即驻留：安装 Nemo 时注册一个后台 daemon（`~/nemo-main`），自动创建/绑定唯一的 **main 群**，用户不再从命令行启动 Nemo。
2. Main 群知晓全部 **sub 群（普通 Nemo 群）**，负责它们的创建、追踪、重启、停止、销毁。
3. Main 群拥有**项目记忆**：知道 "fived"、"weaver" 这类名字对应哪个主 repo 路径，以及别名、默认分支等。
4. Main 群负责 **dispatch**：把一句自然语言任务（如"给 fived 做 feature-abc"）翻译成"解析项目 → 建 worktree → 建 sub 群 → 起 daemon → 可选投递初始 prompt"。
5. Main 群**只负责调度**，不在 main 群里直接写代码；真正的编码工作在 sub 群里完成。

### 非目标（本期不做）

- 跨机器统一调度（main 群只管理本机；远程群只做只读展示可另期讨论）。
- 自动合并 / 自动上线 sub 群产物（沿用 `/fork` 的人工确认原则）。
- 多 main 群 / 多租户（每台机器每个 Lark 应用默认一个 main 群）。
- 替代现有的 `/fork`、`/consult`（它们仍用于群内子线程分支，与 sub 群并行存在）。

---

## 2. 关键概念

| 概念 | 定义 |
|---|---|
| Main 群 | 特殊的 Nemo 群，`~/nemo-main` 为工作目录，常驻 daemon，只做调度与记忆管理。机器上唯一。 |
| Sub 群 | 普通 Nemo 群，每个绑定一个项目目录（通常是某项目的 worktree），拥有独立的 Nemo daemon 与编码 agent。 |
| 项目记忆（Project Registry） | 持久化表：项目名/别名 → 主 repo 路径、默认基线分支、worktree 根目录、备注。 |
| Dispatch | Main 群把任务派发成 sub 群的完整动作：解析项目 → 准备 worktree → 建群 → 起 daemon → 投递初始 prompt → 回报状态。 |
| Worktree 任务 | 一次 dispatch 对应的 git worktree + 分支（如 `feature-abc`），位于该项目配置的 worktree 根目录下。 |
| 初始 prompt（可选） | dispatch 时由用户/模型生成的任务说明，作为 sub 群的第一条任务输入；可省略，省略时 sub 群只准备环境等用户在群里说话。 |

---

## 3. 用户故事与典型对话

### 3.1 首次使用

> 用户安装完成后打开 Lark：
> **main 群**："我是 Nemo Main。我管理这台机器上的所有 Nemo 群。目前还没有记录任何项目，告诉我一个项目名和它的本地路径吧。"
> 用户："fived 在 ~/code/fived"
> **main 群**："已记住 fived → ~/code/fived（主分支 main，worktree 将放在 ~/nemo-worktrees/fived/）。"

### 3.2 典型 dispatch（核心场景，对应需求 4）

> 用户："我要给 fived 做 feature-abc"
> **main 群**（开一张 dispatch 卡，随步骤更新）：
> 1. 解析项目 fived → `~/code/fived`
> 2. 创建 worktree `~/nemo-worktrees/fived/feature-abc`，分支 `feature-abc`（基于 `main`）
> 3. 创建 Lark 群 `fived · feature-abc`
> 4. 启动 sub daemon
> 5. 完成：群链接 + worktree 路径 + "可以直接去群里聊，或现在告诉我初始任务"

若项目未知：

> 用户："给 weaver 做 login-fix"
> **main 群**："我还不认识 weaver，它的主 repo 在本地哪个路径？"
> 用户："~/code/weaver"
> **main 群**：记住 weaver 并继续 dispatch；下次再说 weaver 不再询问。

### 3.3 带初始 prompt 的 dispatch

> 用户："给 fived 做 feature-abc，把登录页的 SSO 按钮改成蓝色，顺便补测试"
> Main 群在 dispatch 完成（或并行）后，把整理好的初始 prompt 投递给 sub 群作为第一轮任务；卡片显示"已附带初始 prompt（N 字）"，sub 群开始工作并在自己群里出卡片。

### 3.4 Sub 群生命周期

> 用户："现在有哪些群？"
> **main 群**：表格列出每个 sub 群：项目、分支、状态（running / stopped / crashed）、群名、最近活动。
> 用户："把 fived 的 feature-abc 停掉 / 重启 / 销毁"
> **main 群**：执行并回报；销毁默认保留 worktree 与分支（需要二次确认才删除工作区）。

### 3.5 记忆管理

> "忘了 weaver" / "weaver 的路径改成 ~/work/weaver" / "fived 别名是 fd" / "列出我记住的项目"
> Main 群直接改项目记忆并确认。

---

## 4. 功能需求

### FR-1 安装即驻留的 Main Daemon

- `nemo install`（或安装脚本最后一步）完成：
  1. 创建 `~/nemo-main`（作为 main 群工作目录，存放 main 群自身的会话状态与 main 元数据）。
  2. 注册系统用户级守护：macOS 用 launchd `LaunchAgent`（`com.nemo.main`，`RunAtLoad` + `KeepAlive`），Linux 用 systemd user unit；参照现有 `com.nemo.browserq` 的 launchd 做法。
  3. 启动 `nemo --main`（等价于以 `~/nemo-main` 为 project dir、带 main 群角色的 daemon）。
- Main daemon 启动时：
  - 读取/创建 main 群：在 Lark 查找描述带 `nemo:main` 标记的群；没有则创建 `Nemo Main`（or `nemo-main@<machine>`），把 operator 拉进群，写 description 标记并置顶配置。
  - 把 `chat_id` 持久化到 `~/.nemo/main/state.json`；重装/重启时复用，不重复建群。
  - **读取 sub 群注册表并执行开机恢复（见 FR-3 "机器重启恢复"）**，然后发送一次启动/恢复卡片，汇报：已恢复的 sub 群、恢复失败的 sub 群及原因、用户主动停止/销毁的群（不恢复）。
- 若安装环境无法自动注册（无 launchd/systemd、权限不足），`nemo install` 明确报错并给出可手动执行的命令，不允许静默降级。
- 卸载：`nemo uninstall` 停掉并移除守护单元，保留数据目录。

### FR-1b 群定位与身份（取代单一的 Workspace 定位）

> **首要目的：避免为同一个目的重复创建 Nemo 子群。** 下面这套 `group_id` + 注册表 + description 标签，主要服务于 dispatch 前的**同目的去重**（详见 FR-5b）；workspace 路径只是辅助键，不是身份。

**旧机制**：`nemo` 不带 `--chat-id` 启动时，用 `workspace:{machine}|{abs(project_dir)}` 去扫 Lark 群的 description，命中且空闲就复用、否则新建；PID 文件按 `chat_id` 存，SQLite 按 `project_dir` 哈希存；`need_mention` 也靠 description 里是否有 `workspace:` 判断。一个群 = 一个 project_dir。

**新模型下的问题**：旧模型里"一个文件夹 = 一个群"，文件夹路径天然是去重键（同一路径找到空闲群就复用、占用才新建）。现在 sub 群由 main 群按 `chat_id` 显式创建和拉起，一个 sub 群可能有多个 worktree（前后端），且需要认领手工旧群、整机重启后找回群。因此用一个**确定性的硬键** `project|branch|repos`（见 FR-5b）替代原来单一的文件夹路径——仍然是查表/精确匹配，不靠自然语言模糊判断。

**新机制**：

- 引入稳定的 **`group_id`**（如 `g-20261216-ab12`），由 main 群在 dispatch 或认领（adopt）时分配，终身不变。
- **唯一事实来源是注册表** `~/.nemo/main/groups.json`：
  `group_id ↔ chat_id ↔ workspaces[]（project/role/repo_path/worktree_path/branch/primary）↔ 启动参数 ↔ pid/status/desired_state`。
  main 群做列表、停止、重启、销毁、崩溃巡检、重启恢复、重复 dispatch 检测时，全部查这份表。
- **Lark 群 description 是跨进程发现标记**（本机状态丢了也能重建）：
  - main 群：`nemo:main`
  - sub 群：`nemo:sub`、`group:<group_id>`、`project:<name>`、`branch:<branch>`、`workspace:<machine>|<主 worktree>`（保留原格式用于兼容、人工可读，也作为主目录标记），多 repo 时追加 `extra-workspaces:<role>=<path>,...`
- **启动参数显式化**：main 拉起 sub daemon 时总是传 `--chat-id <chat_id> --group-id <group_id> --project-dir <主 worktree> [--extra-dir ...]`；带 `--chat-id` 时**跳过 workspace 自动发现**，不做"找空闲群"。
- **状态存储键**：PID 文件继续按 `chat_id`（`~/.nemo/pids/<chat_id>.pid`）；sub 群的 SQLite/会话状态按 `group_id` 寻址（主会话 transcript 仍以主 worktree 为 cwd）；main 群的 DB 在 `~/nemo-main`。
- **查找路径**：
  - 按任务找群（重复 dispatch / 停止 / 重启）：注册表按 `group_id`，或按 `project + branch` 模糊匹配；找不到再回退扫 Lark description 的 `nemo:sub`/`project:` 标签。
  - 按群找进程：注册表 `chat_id` → PID 文件/relay 心跳，交叉校验。
  - 认领未登记群：启动时扫本机 Lark 群 description，凡带 `workspace:`（旧格式）或 `nemo:sub`/`nemo:main` 的、且不在注册表里的，纳入/提示认领。
- **向后兼容**：
  - 用户手工 `nemo --project-dir X`（不带 `--chat-id`/`--group-id`）仍走旧的 workspace 自动发现/建群逻辑，并照旧写 `workspace:` tag；main 群下次巡检会认领它并补写 `nemo:sub` + `group:<id>`。
  - 所有新群（包括 sub 群）仍保留 `workspace:` tag，因此老版本的发现逻辑、诊断检查和 `need_mention` 判定不失效；`need_mention` 判定同时认 `nemo:main` / `nemo:sub`。

### FR-2 Main 群只负责 Dispatch（角色边界）

- Main 群使用 Nemo 现有 agent 运行时，但：
  - system prompt 定义为 **dispatcher 角色**：只做项目记忆管理、群生命周期管理与 dispatch；不直接改代码、不在 `~/nemo-main` 做开发。
  - 工具面收窄：仍可读写调度状态、调用调度工具（见 FR-5）、建群/起进程所需的受控能力；禁止直接 Write/Edit 项目文件（或仅允许写 `~/nemo-main` 与 `~/.nemo/main` 状态文件）。
  - 需要编码的请求一律转成 dispatch 或提示用户"这属于某个 sub 群/需要新 dispatch"。
- Sub 群完全沿用现有 Nemo 行为与卡片/权限模型，不感知调度层（只多一个"来自 main 群派发"的元信息）。

### FR-3 Sub 群生命周期管理

- Main 群维护 sub 群注册表（持久化），每条记录至少包含：
  - `group_id`、`chat_id`、群名、项目名、分支、**workspaces 列表**（每个 repo 一条：role/项目名、repo_path、worktree 路径、分支，单 repo 时长度为 1）、启动参数（agent/model/effort）、PID、状态（`starting` / `running` / `stopped` / `crashed` / `closed`）、创建时间、最近活动时间、初始 prompt 摘要。
- 能力：
  - **创建**：建 Lark 群（命名规则见下）、写 description 标签、起 sub daemon（`python -m nemo --chat-id <id> --project-dir <主 worktree> [--extra-dir <其余 worktree>...]`）、写 PID 文件（复用 `workspace.write_pid_file`）、成功后记录 `running`。
  - **列表**：优先读注册表；展示状态时用 PID/心跳交叉校验（复用 `workspace._is_pid_alive` / relay heartbeat），修正漂移状态。
  - **停止**：向 sub daemon 发 SIGTERM（优雅退出），超时 SIGKILL；状态置 `stopped`。
  - **重启**：停止后以原参数重新拉起；保留化名/参数/会话。
  - **销毁**：停止 daemon → 群默认归档（解除绑定、可选解散群需用户明确确认）→ worktree 与分支默认保留，除非用户说"删除 worktree/分支"并二次确认（与 `/fork` 的"合并/丢弃由人决定"一致）。
  - **认领（adopt）**：启动时扫描本机已有 Nemo 群/进程（PID 文件、进程表、relay 心跳、群 description 标签），把用户之前手工起的普通群纳入注册表，避免"管控之外"的孤儿。
- 崩溃感知（运行期单进程异常退出）：
  - Main daemon 周期性（如 15s）检查 running 记录的 PID/心跳；发现进程消失且非主动停止 → 状态 `crashed`，在 main 群发通知卡片，并给出"重启/销毁/看日志"按钮或自然语言指令。
  - 运行期崩溃默认**不自动重启**（避免任务在无人知晓时被悄悄重复执行）；用户可说"重启它"。
- **机器重启恢复（需求补充）**：
  - 每条 sub 群记录维护 `desired_state`（`running` / `stopped` / `closed`）。用户派发/启动/重启后置为 `running`；用户明确"停止"后置为 `stopped`（销毁后为 `closed`）。该字段与运行态 `status` 分开，作为跨重启的意图依据。
  - 机器重启后，launchd/systemd 的 `RunAtLoad` 自动拉起 main daemon；main 群就绪后**自动扫描注册表**（"查一下之前的子群列表"）：
    - `desired_state=running` 且全部 worktree/分支仍存在、chat 仍可达 → 以原参数（chat_id、主 worktree 路径、extra dirs、agent/model/effort、原会话 resume）重新拉起 sub daemon，恢复其 Lark 会话，状态回到 `running`。
    - `desired_state=stopped` / `closed` → 不自动恢复，仅计入汇报。
    - worktree 已不存在、群不可达或启动失败 → 标记为 `recovery_failed` 并记录原因，不阻塞其他子群的恢复；在汇报卡片中单列，用户可以"重试/销毁"。
  - 恢复动作应**幂等且并发受控**：多个 sub 群可并行恢复但设总体超时；如果某个 sub daemon 进程实际仍存活（例如 main 单独重启而机器未重启），直接接管，不重复拉起。
  - 恢复完成后 main 群发一张**恢复汇报卡**：表格列出 子群 / 项目 / 分支 / worktree / 恢复状态（已恢复 / 未启动 / 恢复失败+原因），让用户一眼确认全部子群与 nemo 都回来了。
  - 机器重启导致的全部进程消失是预期场景，不按"crashed"逐个告警，而是统一走恢复流程与汇报卡。
- Main daemon 自身重启（非整机重启，如 `/restart`、升级、崩溃重拉）：
  - 从持久化注册表恢复；仍存活的 sub daemon 直接接管（不改其 PID），已死的按 `desired_state` 处理并汇报。
  - Sub daemon 生命周期独立于 main 进程，main 重启不应杀掉正在工作的 sub 群。

### FR-4 项目记忆（Project Registry）

- 持久化：`~/.nemo/main/projects.json`（或 main 的 sqlite），可手工读改；main 群是唯一的正常写入口。
- 字段：
  - `name`（规范名，如 `fived`）、`aliases`（如 `fd`）、**`repos` 列表**（`role` 如 backend/frontend、`path` 绝对路径、`default_base` 默认基线分支、`worktree_root` 默认 `~/nemo-worktrees/<repo>/`）、`notes`、`created_at`、`updated_at`。
  - **一个项目可以是多仓库（组合项目）**：例如 `fived` = 后端 `~/code/fived-backend` + 前端 `~/code/fived-web`。单仓库项目就是 `repos` 只有一项；`role` 在单仓库时可省略（视为 primary）。也支持临时跨项目组合 dispatch（见 FR-5）。
- 学习规则：
  - 用户在 main 群给出一句话（"fived 在 ~/code/fived"、"记住 weaver = /path/to/weaver"、"fived 前端在 ~/code/fived-web，后端在 ~/code/fived-backend"）→ 校验路径存在且是 git repo → 写入并回复确认；不是 git repo 时说明原因并询问。
  - 对已存在项目说"再加一个 repo" → 追加到该项目的 `repos`；重名/别名冲突不静默覆盖，先问用户是更新还是新增。
  - 路径支持 `~` 展开；保存绝对路径。
  - Dispatch 时遇到未知项目：直接询问路径，得到后先记入记忆再继续 dispatch（同一次对话内不重复问）。
  - 支持增删改查与别名：自然语言为主；同时提供确定性 slash 命令（`/projects`、`/project add|forget|rename`、`/project add-repo`）。

### FR-5 Dispatch 流程

输入：用户一句话（自然语言）或 slash 命令 `/dispatch <project> <branch> [--prompt <text>] [--from <ref>] [--repo <role>...] [--with <project>[:role]...]`。

1. **解析**：项目名/别名 → registry；分支名（如 `feature-abc`）；可选初始 prompt；可选基线 ref；本次涉及哪些 repo（默认该项目 `repos` 全部；`--repo` 可只选部分；`--with` 可临时拼另一个项目的 repo，如"前端用 fived-web，后端用 weaver"）。
   - 无法确定项目 → 询问路径（并记入记忆）。
   - 分支名冲突（任一 repo 本地/远端已存在同名分支或 worktree 目录已存在）→ 不覆盖，报告是哪个 repo 冲突并询问换名或复用。
   - 项目 repo 有未提交改动：worktree 基于基线分支创建，不触碰主 repo 工作区（可作为备注提示用户）。
2. **准备 worktree（每个 repo 各一个）**：对本次涉及的每个 repo 执行 `git worktree add -b <branch> <worktree_dir> <base>`（默认分支名一致，基线默认 `default_base`，`--from` 可覆盖；目录命名/路径转义需安全化）。
   - **原子性**：任一 repo 的 worktree 创建失败，已创建的本任务 worktree 回滚（或明确登记为失败半成品并报告），不留半套任务。
3. **建群**：分配 `group_id`；群名 `<project> · <branch>`（重名加序号）；description 写标签：`nemo:sub`、`group:<group_id>`、`project:<name>`、`branch:<branch>`、`workspace:<machine>|<主 worktree_path>`（多 repo 时追加 `extra-workspaces:<role>=<path>,...`）；拉 operator 进群；置顶默认配置（复用 `workspace.auto_create_chat` 的逻辑并扩展标签）。
4. **起 daemon**：以主 worktree 为 `--project-dir`，其余 worktree 作为额外可写目录 `--extra-dir` 传入，启动与 main 相同安装来源的 Nemo（同一 Python/解释器或 `~/.local/bin/nemo`），参数：`--chat-id <chat_id> --project-dir <主 worktree> [--extra-dir <其余 worktree>...] [--agent/--model/--effort 继承默认或 dispatch 指定]`；脱离 main 进程组（独立 session/nohup），日志仍写 `~/.nemo/logs/nemo-<pid>.log`。
   - Nemo 需新增可重复的 `--extra-dir`（Claude 映射 `add_dirs`、Codex 映射 `--add-dir`；OpenCode / Antigravity / claude-cli 不支持时**明确报错**，不静默忽略）。
   - Sub 群 agent 的 system prompt / 首条上下文里明确列出每个目录的角色与路径（"后端 = …, 前端 = …"），并要求在对应 worktree 内修改、跨 repo 联调时两边都要验证。
   - `--project-dir`（主 worktree）仍是 session/DB/PID/workspace tag 的键；其余目录只做可写扩展目录，不参与 Nemo 自身的状态寻址。
5. **验证**：等待启动（看日志关键字 / PID 存活 / relay 心跳或群内 start card），超时则把失败原因回显在 dispatch 卡片，并把状态记为 `crashed`、清理半成品（保留日志路径）。
6. **投递初始 prompt（可选）**：
   - 若提供初始 prompt：等 sub daemon 就绪后投递给 sub 群作为第一轮输入（优先走 daemon 支持的注入接口/relay，不依赖用户 token；失败则降级为在 sub 群发一条带 `[来自 main 群]` 前缀的消息或提示用户手动发送，并明确告知失败）。
   - 初始 prompt 模板由 main 群模型生成/整理时，必须包含：任务目标、项目与分支、每个 repo 的角色与 worktree 路径、来自 main 群的上下文、允许的自主范围；不夹带无关对话。
   - 不提供初始 prompt：sub 群就绪后停在空闲，等用户进群开口。
7. **回报**：dispatch 卡片记录每一步结果、群名/chat_id、worktree 路径、分支、PID、初始 prompt 状态；最终在 main 群留一张可回看的总结卡片（含群链接/群名）。

- Dispatch 并发：允许同时多个 dispatch；每个 dispatch 独立状态机。
- 幂等/容错：每一步失败都不留"查不到"的半成品——已建的群/目录/进程写入注册表，标记失败步骤，可由用户说"重试/销毁"。

### FR-5b 同目的去重（Dispatch Idempotency，核心需求）

目标：**同一个目的只存在一个 sub 群**，用户重复说"给 fived 做 feature-abc"不会建出第二个群/第二套 worktree/第二个 daemon。

**去重是硬匹配，不是自然语言语义匹配**：

- 主群的模型**只做一件事**：把用户的一句话解析成结构化参数 `{project, branch, repos}`（项目名/别名走注册表归一化，分支名原样保留）。解析完就是确定性查找，**不遍历群聊内容、不读历史消息、不做语义相似度判断**。
- 三道硬键，任意命中即视为同一目的：
  1. `purpose_key` 精确相等（注册表字段）；
  2. Lark 群 description 里的机器可读标签 `nemo:sub` + `project:<规范名>` + `branch:<分支>` 精确相等（等于把原来"文件夹路径"换成 `project/branch` 这个虚拟路径）；
  3. 物理路径硬冲突：worktree 目录 `~/nemo-worktrees/<repo>/<branch>` 已存在，或 repo 里同名分支已存在（等价于以前"文件夹已存在"）。
- 用户没说分支名时（"我要做某个 feature"）：主群**必须问清或提议一个分支名让用户确认**（提议可按任务描述生成 slug），确认后写入硬键；不允许通过翻别的群内容去猜"是不是同一个 feature"。
- 允许的软提示（仅辅助、不参与判定）：硬键未命中时，主群可以列出同项目现有子群的标题/状态（不再解析内容），问一句"你要的是给已有分支继续，还是新开一个？"——仅在同项目存在子群且任务描述明显可能撞车时使用；用户回答"新建"就直接新建，不会被软匹配拦截。

- **目的键（purpose_key）**：
  - 规范形态：`<project>|<branch>|<sorted repo roles or repo realpaths>`——相当于原来的"文件夹"，只是从单个目录路径升级为"项目 + 分支"的虚拟路径。
  - 单 repo 项目即 `project + branch`；多 repo 项目为项目名 + 分支（repos 集合由项目定义）；临时 `--with` 组合把实际 repo 集合纳入键，避免与普通 fived 任务混淆。
  - 项目名按注册表规范名/别名归一化；分支名去空白、按 git 规则校验后原样比较（git 分支大小写敏感）。
  - 辅助键：主 worktree 的 `realpath`（跨项目路径复用也算同一目的）。
- **去重检查时机**（两道）：
  1. **创建前预检**（便宜）：查注册表 `purpose_key` / `workspaces[].worktree_path` / `repo realpath`；再扫 Lark 群 description 的 `project:` + `branch:` + `nemo:sub` 标签（覆盖注册表丢失或手工建的群）。
  2. **动手前复检**（加锁）：拿到该 `purpose_key` 的进程内/文件锁后重新检查一次，**并发的两次同名 dispatch 串行化**，后到者不会越过预检重复创建。
  3. 磁盘兜底：worktree 目录已存在或 repo 里同名分支已存在 → 也算冲突，不执行 `git worktree add -b` 覆盖。
- **命中已有群时的行为**（按已有群状态）：
  - `starting` / `running` / `crashed` / `stopped`：**不新建**。回复已有群名 + `chat_id`/链接 + 当前状态，并给出选项："去这个群继续 / 重启它 / 换个分支名"。用户明确说"复用/继续"（或 `--reuse`）时：向已有群投递新的初始 prompt（若提供），或直接引导用户进群；不重复建 worktree、不重复起进程。
  - `closed`（曾销毁）但 worktree/分支保留：提示"该任务的 worktree 与分支还在，要恢复这个群还是重新派发一个新任务？"；用户确认复用则重建群/daemon 挂在原 worktree 上（`group_id` 可沿用或记录别名映射），确认新建则必须先改名或显式 `--force` 才允许。
  - 命中但数据库/注册表里的群已经不可用（群解散、worktree 丢失）：标记 stale，允许用户确认后重建，并清掉旧记录。
- **允许并行的情形**：不同项目同分支名、同项目不同分支、同项目同分支但用户显式要求"另开一个"（需二次确认，并生成带后缀的群名与独立 worktree，如 `feature-abc~2`，purpose_key 加后缀区分）。
- **注册表与 description 都要写 purpose 信息**：注册表记录 `purpose_key`；群 description 的 `project:`/`branch:`/`extra-workspaces:` 标签保证即使本机状态丢失也能从 Lark 侧重建去重判断。
- **认领也参与去重**：手工起的旧群（带 `workspace:` tag 或 worktree 路径匹配）被认领后立即写入 `purpose_key`，后续同目的 dispatch 会命中它而不是新建。
- 验收：重复说同一句 dispatch（间隔任意时间、包含 main daemon 重启后）始终只有 1 个 sub 群、1 个 worktree、1 个 daemon；并发同时说两次也只产生 1 个。

### FR-6 卡片与交互

- Dispatch 进度卡：一张卡随步骤 PATCH（沿用单卡模型），显示步骤清单、当前步骤、耗时、失败原因。
- Main 群列表/状态回复：markdown 表格（群名、项目、分支、状态、worktree、最近活动）。
- 通知卡：sub 群崩溃、启动失败、销毁确认。
- 所有破坏性操作（删 worktree/分支、解散 Lark 群、停止正在跑任务的群）需要用户明确确认（按钮或再次文字确认）。
- 支持自然语言与确定性 slash 命令两条路径；slash 命令用于精确操作和排障。

### FR-8 多机器：一个统一主群管理多台机器（演进阶段）

**行业参考（2026 年主流形态，均为"控制面 + 执行节点"分离）**：

| 产品 | 形态 | 对 Nemo 的启发 |
|---|---|---|
| **Grok Bot**（xAI） | 命名 Bot，每个 Bot 有持久云端 computer，常驻 24/7，可从手机管理；控制面在云端，执行在执行环境 | 主群像控制面，机器像被调度的 computer；主群可以不依赖某台个人机器在线 |
| **Claude Code Remote Control** | 本机 session 留在本机执行，手机/浏览器远程接入；多台机器各自作为 device card 出现在控制端 | 执行留在机器上，控制面统一展示各设备与 session |
| **Claude Code Cloud Sessions** | 会话跑在 Anthropic 自己的云端机器，与本地机器并列 | cloud worker 与 local node 可以同构为"节点" |
| **Cursor Self-Hosted Machines / Cloud Agents** | 云控面（loop/inference/planning）；企业内机器运行 outbound worker（主动长连接），按 pool 认领任务；空闲超时/休眠，checkout 与凭据留在本机 | 节点用 outbound 连接穿过 NAT；任务由可用节点认领；注意 workspace 本地态与上下文分离 |
| **Devin Managed Devins** | 编排 session 把任务拆给子 session，各自在隔离 VM 跑 | 主群→分派→子群的分层与子群独立生命周期一致 |
| **OpenHands / Factory Workstreams** | 平台编排并行 agent 执行 | 统一任务列表与状态聚合 |
| **Codex** | cloud tasks（ChatGPT 托管）与本地 app/CLI 并行；桌面端远程 SSH 仍受限 | 本地与云端节点并存是常态，不必二选一 |

**结论**：可以做，且主流做法不是"让所有机器都有主群再互相通信"，而是**一个控制面（统一主群）+ N 个执行节点（每台机器一个轻量 node）**。

- **角色**：
  - **统一主群（control plane）**：全局唯一（按用户/应用），承载项目记忆、机器列表、跨机器去重、dispatch、生命周期编排、恢复汇报。运行在用户指定的一台常驻机器（hub），或托管在 relay/云端（像 Grok Bot 的常驻控制面）；即使某些机器休眠，主群仍可用并只对失联节点标 offline。
  - **执行节点（`nemo node`）**：每台机器安装的轻量常驻组件（launchd/systemd + 重连），不建自己的 Lark 主群、不直接和 Lark 聊天；主动**出站**连接 relay/hub（沿用 relay 的跨设备架构，类似 Cursor worker 的 outbound 长连接），上报：机器名、在线心跳、能力（agent/model 可用性、git）、本地项目目录、本机 sub 群及状态；接收并执行指令：准备 worktree、拉起/停止/重启 sub daemon、上报结果与日志摘要。
- **数据归属（控制面 vs 节点）**：
  - 控制面（`~/.nemo/main/` 或云端状态库）：`machines[]`、`projects.json`（项目可绑定 `machine`；同名项目在不同机器上作为不同条目）、`groups.json`（每条加 `machine`/`node` 字段、`purpose_key` 全局唯一判断）、dispatch 记录。
  - 节点本地：worktree、源码、git 凭据、sub daemon 进程与日志、本地 SQLite/会话 transcript——**代码和凭据绝不离开本机**（与 Cursor/Remote Control 相同的边界）。
  - Sub 群仍是普通 Lark 群，由 relay 把消息路由到该 sub daemon 所在机器（现有 relay heartbeat 已带 `machine` 字段，天然支持跨设备占群）；无需改 Lark 侧。
- **Dispatch 跨机器**：
  - 项目记忆记录 `fived` 所在机器；`给 fived 做 feature-abc` 自动路由到该机器的 node；项目在多台机器上都注册时，主群问"在哪台机器上做？"，或用户指明的 `@machine` / `--machine` 直接选。
  - 去重键升级为 `machine|purpose_key`：**全局防重**——同一目的在其他机器已有活跃子群时也提示出来（"mac-studio 上已有 fived｜feature-abc 在跑，要复用还是在这台另开？"），显式确认才允许跨机双开。
  - 节点离线 / 不在本机：主群返回"目标机器离线（最后心跳时间）"，不排队乱建；可选把任务排队，等节点上线后自动 dispatch（需用户确认）。
- **重启恢复扩展**：
  - 每台机器开机后 node 自启并向主群重新注册；主动上报本机 `desired_state=running` 的子群并按本机流程恢复，主群汇总进恢复汇报卡（按机器分组）。
  - 整机长时间离线：其子群在列表中显示 offline（而非 crashed），重连后恢复。
- **安全**：节点用 profile 凭据 + 机器 id 向 relay/hub 认证；控制指令带签名/凭据校验；节点只接受来自主群控制面的指令（且只能操作自己登记过的 worktree/sub 群）；子群继续沿用现有群权限模型。
- **里程碑**：多节点放到 P4（P0-P2 先把单机主群做稳；node 协议与 relay 扩展在 P3 末开始设计；P4 实现机器注册、跨机 dispatch、跨机去重、汇总恢复）。若希望先跑通跨机，P0 的数据模型就预留 `machine` 字段与 `machines.json`。

### FR-7 权限与安全

- Main 群操作（dispatch、销毁、改记忆、停止/重启）走现有 `is_authorized_sender` / owner & coowner / guest 体系；guest 默认不可 dispatch 或销毁（可按群配置）。
- Main 群生成传给 sub 群的初始 prompt 时，不得泄露其他群的对话内容或凭据；只带任务必需信息。
- Worktree 路径、分支名、群名在进入 git 命令前做参数校验（拒绝路径穿越、空名、非法字符；分支名符合 git check-ref-format）。
- Sub daemon 继承 main 的环境/凭据（`~/.nemo/<profile>.json`），不新增凭据存储。

---

## 5. 非功能需求

- **持久性**：项目记忆、sub 群注册表（含 `desired_state`）、main 群绑定必须落盘；main daemon 被杀/升级/机器重启后能恢复，不重复建 main 群、不重复起同一 sub 群；整机重启后自动恢复处于运行意图的 sub 群并汇报恢复结果。
- **可观测性**：每个 dispatch 与生命周期动作写日志（main 日志 + 状态表）；卡片能定位失败步骤与子进程日志路径。
- **隔离性**：每个 sub 群独立进程与 worktree；sub 群之间的会话、DB、worktree 不共享可写目录（沿用 `/fork` 的隔离思路）。
- **资源约束**：可配置最大并发 sub 群数（如默认 `MAX_SUB_GROUPS`），超限拒绝新 dispatch 并提示先销毁/停止。
- **平台**：首发 macOS；Linux 用 systemd user unit 等价支持，不支持时明确报错。
- **升级**：`pipx upgrade captain-nemo` 后 main daemon 需重启生效；复用现有 lifecycle 重启逻辑，不中断已运行的 sub daemon。

---

## 6. 数据模型（草案）

```jsonc
// ~/.nemo/main/state.json
{
  "chat_id": "oc_main",             // main 群
  "machine": "mac-studio",
  "installed_at": "2026-12-16T...",
  "control_plane": "local",         // local（主群常驻本机 hub）| hosted（relay/云端控制面）
  "machines": [                     // FR-8 多节点；单机时只有本机一条
    {"name": "mac-studio", "role": "hub", "node_version": "0.5.0", "last_seen_at": "..."},
    {"name": "minici16g", "role": "node", "node_version": "0.5.0", "last_seen_at": "..."}
  ]
}

// ~/.nemo/main/projects.json
{
  "projects": [
    {
      "name": "fived",
      "aliases": ["fd"],
      "machine": "mac-studio",     // FR-8：项目绑定在哪台机器（单机时恒为本机）
      "repos": [
        {
          "role": "backend",
          "path": "/Users/x/code/fived-backend",
          "default_base": "main",
          "worktree_root": "~/nemo-worktrees/fived-backend"
        },
        {
          "role": "frontend",
          "path": "/Users/x/code/fived-web",
          "default_base": "main",
          "worktree_root": "~/nemo-worktrees/fived-web"
        }
      ],
      "notes": "",
      "created_at": "...",
      "updated_at": "..."
    }
  ]
}

// ~/.nemo/main/groups.json
{
  "groups": [
    {
      "group_id": "g-20261216-ab12",
      "chat_id": "oc_sub_...",
      "machine": "mac-studio",      // FR-8：子群 daemon 所在机器
      "name": "fived · feature-abc",
      "project": "fived",
      "branch": "feature-abc",
      "purpose_key": "fived|feature-abc|backend,frontend",
      "workspaces": [
        {
          "role": "backend",
          "repo_path": "/Users/x/code/fived-backend",
          "worktree_path": "/Users/x/nemo-worktrees/fived-backend/feature-abc",
          "branch": "feature-abc",
          "primary": true
        },
        {
          "role": "frontend",
          "repo_path": "/Users/x/code/fived-web",
          "worktree_path": "/Users/x/nemo-worktrees/fived-web/feature-abc",
          "branch": "feature-abc",
          "primary": false
        }
      ],
      "pid": 12345,
      "desired_state": "running",   // running | stopped | closed —— 重启后是否自动恢复
      "status": "running",          // starting | running | stopped | crashed | closed | recovery_failed
      "agent": "claude",
      "model": "claude-opus-5",
      "effort": "",
      "initial_prompt_summary": "...",
      "created_at": "...",
      "last_seen_at": "..."
    }
  ]
}
```

---

## 7. 架构与代码落点（初稿）

- `nemo/main_group.py`（新）：main 群角色、启动/恢复、扫描认领、生命周期巡检、崩溃通知。
- `nemo/project_registry.py`（新）：项目记忆读写、别名解析、路径校验。
- `nemo/dispatch.py`（新）：dispatch 状态机（解析 → worktree → 建群 → 起 daemon → 初始 prompt → 回报），含错误清理与幂等记录。
- `nemo/lifecycle.py` / 新 `nemo/service_install.py`：`nemo install/uninstall`、launchd plist 生成（沿用 `com.nemo.browserq` 模式）、systemd unit。
- `nemo/__main__.py`：新增 `--main` 角色、`--extra-dir`（可重复）、`--group-id` 与 `install/uninstall` 子命令。
- `nemo/workspace.py`：保留旧的 workspace 自动发现作为手工启动兼容路径；新增 description 标签读写（`nemo:main`/`nemo:sub`/`group:`/`project:`/`branch:`/`extra-workspaces:`）。
- `nemo/db.py`：sub 群（带 `--group-id`）的 SQLite 按 `group_id` 寻址；无 `group_id` 时沿用 project_dir 哈希。
- `nemo/claude_agent.py` / `nemo/codex_agent.py`：把主会话的 extra dirs 透传到 `add_dirs` / `--add-dir`（目前仅在 fork workspace 路径接入了 `add_dirs`）；`opencode_agent.py` / `antigravity_agent.py` / `claude_cli_agent.py` 不支持时显式报错。
- `nemo/workspace.py`：抽出建群/标签逻辑供 dispatch 复用；新增 subgroup 标签格式（`nemo:sub`、`project:`、`branch:`、`repos:`）。
- `nemo/agent.py`：main 群角色提示与工具面收窄走 adapter/prompt 层；sub daemon 支持"第一轮由 main 投递"的入口（优先通过现有 relay/内部消息注入，避免新开后门）。
- 新增 slash 命令：`/projects`、`/project`、`/groups`、`/dispatch`、`/sub stop|restart|destroy`（仅在 main 群有效；普通群沿用 `/fork` 等现有命令）。
- 进程拉起：dispatch 以 `python -m nemo`（或安装入口的同解释器）独立 session 启动；环境沿用 `env_sanitize.scrub_inherited_session_env` 规则，`--chat-id` 显式传入避免 workspace 自动发现误绑。

关键复用：
- 建群 + 拉人 + 头像 + 置顶配置：`workspace.auto_create_chat`。
- PID 文件 / 存活判断 / 心跳：`workspace.write_pid_file`、`_is_pid_alive`、relay heartbeat。
- worktree 安全操作模板：`fork_workspace._run`（清理泄露的 `GIT_*` 环境变量、`-c user.name/email`、超时与错误处理）。
- 单卡 progressed PATCH / 卡片降级：`turn_cards` + `lark_channel`。

---

## 8. 里程碑

### P0 — 调度 MVP（main 群手动可起）
- `nemo --main` 启动 main 群（可先用命令行拉起验证）。
- 项目记忆（自然语言 + 文件持久化；数据模型从第一天就按多 repo 组合项目设计）。
- Dispatch 基本链路（单 repo 先行）：解析项目 → `git worktree add` → 建群 → 起 sub daemon → 进度卡。
- 验收：对话"给 fived 做 feature-abc"能产出可用的 sub 群与 worktree。

### P1 — 生命周期与可靠性 + 多 repo（前后端一起做）
- `groups.json` 注册表、列表、停止/重启/销毁、崩溃巡检与通知、main 重启恢复、认领旧群。
- 整机重启恢复：`desired_state` 持久化、开机后自动恢复 sub 群（参数/worktree/会话）、恢复汇报卡、失败单列与重试。
- **多 repo 任务**：`--extra-dir` / `add_dirs` 透传、多项目 worktree 原子创建/回滚、多 repo 上下文提示、`/dispatch --repo/--with`、恢复时校验全部 worktree。
- 初始 prompt 投递（含失败降级）。
- 并发上限、**同目的去重（FR-5b：purpose_key、两道预检+锁、命中已有群的处理）**。

### P2 — 安装即驻留
- `nemo install` / `nemo uninstall`，launchd LaunchAgent（macOS），`~/nemo-main` 初始化，main 群自动建群/复用，重装幂等。
- 升级路径（pipx upgrade + main daemon 重启不伤 sub 群）。

### P3 — 体验打磨
- 状态总览卡片、别名/记忆管理命令、状态标签（群 tabs）、日志跳转、Linux systemd 支持。
- 端到端测试（`scripts/e2e_test.py --main`）：真实 Lark 建群派发、worktree 验证、停止/销毁、main 重启恢复。

### P4 — 多机器统一主群（FR-8）
- `nemo node` 节点 daemon（出站长连接、机器注册、心跳、能力上报）、relay 节点通道。
- 控制面 `machines[]`、项目按机器绑定、跨机 dispatch 与全局去重、按机器分组的恢复汇报。
- 节点离线/重连语义、节点侧指令鉴权。

---

## 9. 验收标准（摘要）

1. 安装后机器重启，无需任何终端命令，main 群 daemon 自动恢复并发出状态卡；不会建出第二个 main 群。
1b. 机器重启后，main 群会列出重启前的全部子群并自动恢复其中之前处于运行/派发状态的 sub nemo（恢复原 chat_id、worktree、分支、会话与参数）；用户主动停止/销毁的群不被拉起；失败的子群在汇报卡里单独说明原因且可重试。恢复后各子群在 Lark 里可继续对话。
2. 首次说 "fived 在 <path>" 后，项目被持久记录；再次说 "给 fived 做 feature-x" 不再询问路径，并成功创建 worktree、建群、起 daemon。
3. 对未知项目发起 dispatch 时，main 群会问路径；回答后完成 dispatch 且该项目被记住。
4. Dispatch 可带初始 prompt，sub 群第一轮按该 prompt 开始工作；不带则 sub 群空转待命。
5. main 群能列出全部 sub 群及真实存活状态；停止/重启/销毁生效；进程崩溃在 main 群出现通知。
6. 销毁默认保留 worktree 与分支；删除任何工作区/群需二次确认。
7. main 群自身不产出代码改动；所有编码在 sub 群对应的 worktree 内完成。
8. main daemon 重启不会终止运行中的 sub daemon，并能在启动后正确恢复其记录。
9. 多 repo 场景：登记 `fived` 的前端+后端两个 repo 后，"给 fived 做 feature-abc"会为两个 repo 各建 worktree、只建一个 sub 群，sub 群内可同时读写前后端两个 worktree，且机器人能说清每个目录的角色；机器重启后两个 worktree 都被校验并恢复。
10. 同目的去重：重复（或并发）说"给 fived 做 feature-abc"只产生 1 个 sub 群、1 套 worktree、1 个 daemon；重复时返回已有群及其状态，不新建；main 重启后、以及认领手工旧群后，去重判断依然生效。

---

## 10. 待确认的开放问题

1. **Worktree 根目录**：默认放项目旁（`<repo>-worktrees/`）、固定 `~/nemo-worktrees/<repo>/`，还是项目内 `.worktrees/`？PRD 暂定按 repo 为 `~/nemo-worktrees/<repo>/<branch>`，可按项目覆盖。
2. **Main 群基础路径**：需求写"在 `~/nemo-main` 下创建 nemo 群"——理解为 main daemon 的 project dir 为 `~/nemo-main`（状态/记忆另存 `~/.nemo/main/`），还是全部状态都放 `~/nemo-main/` 下？
3. **销毁 sub 群时 Lark 群的处理**：归档（保留历史、不再绑定）还是直接解散？PRD 暂定默认归档、解散需显式确认。
4. **初始 prompt 投递通道**：优先 relay 注入 / 内部队列；若部署未配 relay，是否接受 `lark_api.send_text` 在目标群发一条 bot 消息作为降级（可能触发自己的事件循环，需要标注来源过滤）？
5. **自动重启策略**：运行期 sub daemon 崩溃仅通知（人工确认重启），整机重启后则自动恢复 `desired_state=running` 的子群。两者区分是否符合预期？是否希望崩溃也自动重试有限次数？
6. **跨任务的结构化参数**：`/dispatch` 是否需要支持 `--agent` / `--model` / `--effort` / `--base`，还是首版只跟全局默认。
7. **多 repo 的分支命名**：各 repo 默认同名分支（`feature-abc`），还是允许每个 repo 指定不同分支名/基线？PRD 暂定同名、基线按各 repo 的 `default_base`，可用 `--from` 统一覆盖。
8. **多 repo 主目录选择**：哪个 repo 作为 `--project-dir`（影响 Nemo 的 DB/workspace tag/群名）？PRD 暂定 `repos` 第一项或显式 `primary` 标记；跨项目组合时以被点名的第一个项目为主。
9. **多机器控制面放哪**（FR-8）：主群放用户指定的一台常驻机器（hub，本机 `~/.nemo/main/`），还是像 Grok Bot 那样把控制面放到 relay/云端（任何机器休眠主群仍在线）？PRD 暂定先支持"hub 机器 + 出站 node"，hosted 控制面作为后续选项。
10. **节点指令通道**：复用现有 relay（大量单机已在用、天然出站）还是新建独立 node WebSocket 通道？暂定复用 relay + 新 `/node/*` 端点。
11. **跨机排队**：目标机器离线时，任务直接报错还是允许排队等节点上线自动派发？暂定报错 + 可选排队（需确认）。
