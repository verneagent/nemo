# CardKit 组件级 API + 流式文本 — 实施计划

状态：Phase 0 完成 — G4a scope 已开通（lark-console，version 2.0.2）；G1/G2/G4b/Q1/Q2
复测完毕，结论已写回 §2.4/§2.5；G3 代码级结论（§2.5）；preflight 已实现并 live 验证（§2.6）。
下一步：Stage A（§4）。
范围：`nemo` 主对话的 turn 卡片
最后更新：2026-12-11（Phase 0 复测完成，全部 gate 有结论）

---

## 0. 结论摘要

- **目标**：把 turn 卡片从“每次 progress 都重建整卡并 PATCH”迁移到 CardKit 的组件级增量更新，
  并在此基础上提供答案的流式（打字机）呈现。
- **最大收益**：解决 2026-11-15 edge-403 事故的根因——整卡 PATCH 的 payload 与频率压力。
- **不是重写**：legacy PATCH 路径永久保留，作为每张卡创建时即可选定的传输方式。
- **安全策略**：拆成三个可独立回滚的阶段（A 传输 / B 假流式 / C 真流式），
  先做风险最低、收益最大的 Stage A。
- **前置门槛**：Phase 0 必须先验证 4 个假设，其中 3 个不验证就不能写实现
  （见 §2.4）。

---

## 1. 背景

### 1.1 现状链路

```
turn event (ProgressEvent)
  → agent.py::_update_working()
  → cards.build_turn_card("working", ...)      # 从头构建整张卡
  → channel.update_progress_card(message_id, card)
  → lark_api.update_card()                     # PATCH /im/v1/messages/:id
```

关键代码位置：

| 位置 | 作用 |
| --- | --- |
| `nemo/cards.py:1647` `build_turn_card()` | 按 phase 构建完整卡片 JSON |
| `nemo/cards.py:1593` `_working_elements()` | working 卡的元素布局（状态行、时间线、Stop） |
| `nemo/agent.py:3861` `_update_working()` | 每次事件重绘整卡 |
| `nemo/agent.py:72` `PROGRESS_PATCH_MIN_INTERVAL=1.0s` | progress 刷新节流 |
| `nemo/agent.py:63` `TURN_CARD_ROLLOVER_BYTE_LIMIT=22000` | 整卡超过 22KB 时切 part |
| `nemo/lark_channel.py:39` `EDGE_403_COOLDOWN=15s` | edge 403 后暂停 progress 刷新 |
| `nemo/lark_channel.py:548` `update_card()` | PATCH，失败时发替换卡 |
| `nemo/lark_channel.py:561` `update_progress_card()` | progress 专用：edge 403 时丢弃而非换卡 |
| `nemo/lark/api.py:104` `update_card()` | PATCH 实现，含 230099 去 schema 兜底 |

### 1.2 三个真实痛点

**P1 — 整卡重绘导致的 edge-403 风险**

每个 progress event 都重建并 PATCH 整张卡。工具密集的回合会产生每秒多次 PATCH；
2026-11-15 的 `oc_9d7ad8e2…` 事故中，volc-dcdn 对卡片编辑封锁了一分钟，
期间一只回合被拆成了五张 “Working…” 卡。事故后加入了 1 秒节流，
但这是用**减少信息新鲜度**换稳定性，且并未消除单次 payload 最大可达 ~22KB 的事实。

**P2 — 回答没有流式**

`AnswerEvent` 只在整个回答完成时发出（`claude_turn.py:592/1156/1413`、
`opencode_agent.py:256`、`codex_agent.py:415`），Working 卡在整个生成期间只有工具时间线。
用户无法看到回答正在生成，这与 CLI 体验差距最大。

**P3 — 长回合的卡片膨胀**

时间线随回合增长，整卡最终撞上 22KB rollover 阈值，回合被切成多张卡，
破坏“一回合一张卡”的模型。组件化后时间线用 `append` 增量添加，
不再每次重发；但 30KB / 200 组件的卡片上限仍然存在，rollover 不能删除。

### 1.3 非目标

- 不迁移 Monitor 卡、fork/consult 卡、AskUserQuestion 独立卡（首期只做主 turn 卡）。
- 不把 CardKit 作为唯一路径；legacy PATCH 永久保留。
- 不解决 30KB / 200 组件上限。
- 不解决初次发送卡片时的 edge 403。
- 不改变 relay：CardKit 是出站 API，relay 无需改动。

---

## 2. API 事实（已从官方文档核实）

来源：
- https://open.feishu.cn/document/cardkit-v1/streaming-updates-openapi-overview
- https://open.feishu.cn/document/cardkit-v1/card/create
- https://open.feishu.cn/document/cardkit-v1/card/update
- https://open.feishu.cn/document/cardkit-v1/card/settings
- https://open.feishu.cn/document/cardkit-v1/card-element/content
- https://open.feishu.cn/document/cardkit-v1/card-element/create
- https://open.feishu.cn/document/cardkit-v1/card-element/patch
- https://open.feishu.cn/document/cardkit-v1/feishu-card-resource-overview

### 2.1 端点

| 操作 | 方法与路径 | 关键请求字段 |
| --- | --- | --- |
| 创建卡片实体 | `POST /open-apis/cardkit/v1/cards` | `type="card_json"`, `data="<卡 JSON 字符串>"` |
| 发送实体 | `POST /open-apis/im/v1/messages?receive_id_type=chat_id` | `msg_type="interactive"`, `content={"type":"card","data":{"card_id":…}}` |
| 全量更新实体 | `PUT /open-apis/cardkit/v1/cards/:card_id` | `card`, `sequence`, `uuid` |
| 更新卡片配置 | `PATCH /open-apis/cardkit/v1/cards/:card_id/settings` | `settings="<JSON 字符串>"`, `sequence`, `uuid` |
| 流式更新文本 | `PUT /open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content` | `content`（1–100000 字符）, `sequence`, `uuid` |
| 新增组件 | `POST /open-apis/cardkit/v1/cards/:card_id/elements` | `type=append/insert_after/insert_before`, `target_element_id`, `elements`, `sequence`, `uuid` |
| 更新组件属性 | `PATCH /open-apis/cardkit/v1/cards/:card_id/elements/:element_id` | 组件 patch, `sequence`, `uuid` |
| 删除组件 | `DELETE /open-apis/cardkit/v1/cards/:card_id/elements/:element_id` | `sequence`, `uuid` |
| 批量更新 | `POST /open-apis/cardkit/v1/cards/:card_id/batch_update` | 多个元素操作，单次提交 |

可用的 `append` 目标包括容器类组件（`collapsible_panel` 等），
因此时间线可以在面板内部追加。

### 2.2 限制

| 限制 | 值 | 影响 |
| --- | --- | --- |
| 单卡操作频率 | 10 次/秒 | 流式推送与 progress 更新共享此配额 |
| 接口频率 | 1000 次/分钟、50 次/秒 | 全局 |
| `sequence` | int32，1–2147483647，**严格递增** | 错序报 `300317` |
| 卡片实体有效期 | 14 天 | 过期报 `200750` |
| 流式模式自动关闭 | 开启后 10 分钟 | 长回答需自管时限 |
| 卡片体积 | < 30KB | 与 PATCH 相同，未改善 |
| 卡片结构 | 仅 JSON 2.0 | 230099 去 schema 兜底路径不能建实体 |
| 客户端 | ≥ 7.20 | 低版本显示升级提示 |
| 权限 | `cardkit:card:write` | 需开发者后台手动授权 |
| 发送限制 | 实体只能发送一次，且必须由创建应用发送 | 每次换卡都要重新创建 |

### 2.3 流式模式语义（重要）

- 流式文本接口接收**全量累计文本**，平台自行计算前缀增量并做打字机渲染。
  新旧文本前缀不一致时全量直接上屏，无打字机效果。
- **流式模式开启期间，卡片交互回调无法更新卡片。**
  回调本身仍会到达、业务逻辑仍可执行；不能做的是“在回调响应里返回新卡”
  以及“收到回调后立即调更新接口”。必须先 `streaming_mode=false`。
- 流式期间卡片不可转发；消息预览显示 `[生成中...]` 或自定义摘要。
- 文档称流式模式下调用卡片/组件接口不触发 QPS 限制；
  单卡 10 次/秒的建议上限是否同时豁免，Phase 0 实测确认。

### 2.4 仍未验证的假设（Phase 0 Gate）

以下 4 项必须在写实现前实测，结果直接决定架构：

| # | 假设 | 不成立时的对策 | 2026-12-11 实测 |
| --- | --- | --- | --- |
| G1 | 实体消息仍可用 `PATCH /im/v1/messages/:id` 更新 | 回退链改为：同 uuid 重试 → 整卡 PUT → 发新卡 | ⛔ **已证伪**（复测）：PATCH 返回 code=0 但摧毁实体元素结构（后续元素操作 → 300315）；entity 卡永不 legacy PATCH，回退链定稿 |
| G2 | thread reply 接受卡片实体（topic 群 / `/fork`） | 这两类场景固定走 legacy | ✅ **通过**（复测）：plain + in-thread 均 code=0；但实体→消息绑定 **1:1**（第二次绑定 → 200780），替换必须新实体+新卡 |
| G3 | `include_partial_messages` 的流与 `ResultLedger` / steer drain / idle drainer 兼容 | Stage C 暂缓，只保留 Stage B | ✅ 代码级结论：兼容（§2.5）；测试证明仍是 Stage C 的 gate |
| G4 | 本 tenant 的 `cardkit:card:write` 已授权，且流式 QPS 豁免符合文档 | 自动降级为 legacy，并在启动日志中写明 | ✅ **a 已授权**（lark-console 开通 + version 2.0.2 发布，probe ok）；**b 已实测**：流式期间 15 连发 0 拒绝（§2.5） |

**G4a 已解除**（2026-12-11）：`cardkit:card:write` 经 lark-console console API
（`scopes add` + `version publish`，version 2.0.2，auto-approval）开通，
`probe_cardkit` → ok（200740 分支实测确认）。四项 gate 全部有结论，
见 §2.5「复测记录」；Stage A 可以动工。

### 2.5 Phase 0 实测记录（2026-12-11）

环境：tenant = `~/.nemo/default.json` 所指应用（`cli_a9583021bef89ed4`，
**open.larksuite.com** 国际版）。spike 脚本为一次性脚本（`$TMPDIR`，不进仓库）。

**实测结果**

| 步骤 | 结果 |
| --- | --- |
| tenant token | ✅ 正常 |
| `POST /cardkit/v1/cards`（创建实体） | ❌ HTTP 400 `code=99991672` “Access denied. One of the following scopes is required: [cardkit:card:write]” |
| 端点存在性 | ✅ 返回的是 scope 错误而非 404 → **CardKit 端点在 larksuite.com 上存在**，只差授权 |
| G1 / G2 / G4b / Q1–Q5 | ⛔ 全部被 G4a 阻塞，未测（后 G4a 已开通，复测结论见下方「复测记录」） |

**从官方文档核实的请求格式**（spike 已按此编码，开通后可直接复测）

| 操作 | 格式要点 |
| --- | --- |
| 创建实体 | `POST /cardkit/v1/cards`，`{"type":"card_json","data":"<转义卡片JSON>"}`；必须 schema 2.0；`update_multi` 不得为 false（300302）；响应 `data.card_id` |
| 发送实体 | `POST /im/v1/messages?receive_id_type=chat_id`，`content` 为 `{"type":"card","data":{"card_id":…}}` 的转义串；实体只能发送一次且必须由创建应用发送（300311） |
| 全量更新 | `PUT /cardkit/v1/cards/:card_id`，`{"card":{"type":"card_json","data":…},"uuid":?,"sequence":int}` |
| 更新配置 | `PATCH /cardkit/v1/cards/:card_id/settings`，`{"settings":"<转义 {config,card_link}>","uuid":?,"sequence":int}` |
| 流式文本 | `PUT …/elements/:element_id/content`，`{"uuid":?,"content":"<全量文本 1–100000>","sequence":int}`；需 streaming_mode 已开（否则 300309）；element_id 必须是 plain_text/markdown（300310） |
| 新增组件 | `POST …/elements`，`{"type":"append|insert_before|insert_after","target_element_id":?,"uuid":?,"sequence":int,"elements":"<转义数组>"}`；append 的 target 必须是容器组件，缺省追加到 body 末尾 |
| 关键错误码 | 300317 sequence 非严格递增；200750 实体过期（14 天）；200770 UUID 冲突；200810 交互进行中；200850 流式超时自动关闭（10 分钟）；200740 实体不存在 |
| 频率 | 单实体 10 次/秒；全局 1000 次/分钟、50 次/秒；**streaming_mode 开启期间文档称不触发 QPS**（G4b 已实测：流式 15 连发 content 更新 0 拒绝，≈1.8 ops/s 网络受限，§2.5 复测记录） |

**G3 代码级结论（SDK 侧，2026-12-11）**

- `claude_agent_sdk`（本机安装版）：`ClaudeAgentOptions.include_partial_messages:
  bool = False` 存在；为 True 时 transport 给 CLI 追加 `--include-partial-messages`
  （`subprocess_cli.py:267`）。
- `StreamEvent` 是 `Message` union 的一等成员，走**同一条** `receive_messages()`
  单消费者流；`event` 字段携带原始 Anthropic stream event（含
  `content_block_delta.text_delta`）。
- `ResultLedger` 不受影响：`ledger.consume()` 全仓库只有两个调用点
  （`claude_turn.py:581` boundary drain、`claude_turn.py:1252` 主循环），
  都包在 `isinstance(message, ResultMessage)` 里；StreamEvent 不触发。
  boundary drain 与 idle drainer 同理只认 ResultMessage。
- 当前 dispatch 链（`claude_turn.py:1094` 起）没有 StreamEvent 分支 →
  落入通用 `else`：`log.info("turn msg: StreamEvent")` 并**刷新 progress 时钟**
  （`last_progress_at`）。Stage C 的实现（2026-12-12）：在链首加显式
  StreamEvent 分支，只把 `content_block_delta.text_delta` 映射为
  `AnswerDeltaEvent`，并把它算作 progress——开着 partial messages 时长回答
  生成期间 watchdog 会一直看到 progress（对真挂死仍然有效：CLI 挂死则不再发
  delta），且不产生逐 token 的日志。
- 结论：**开启该 flag 对现有账目/边界机制安全**，且已有测试证明：
  `test_a_text_delta_stream_is_forwarded_as_answer_deltas` +
  `test_control_without_stream_events_the_answer_still_arrives_whole`，
  `tests/test_turn.py` 的全部 ResultLedger/steer 用例在 partial 流下照常绿。

### 2.6 preflight 能力探测（Phase 0 交付物 3，已实现）

- `nemo/preflight.py`：`cardkit_enabled()`（`NEMO_CARDKIT` / `NEMO_CARDKIT_CHATS`
  门控，§5.1 语义）、`probe_cardkit()`、`announce_cardkit_capability()`。
- **探测设计（无副作用）**：`PATCH /cardkit/v1/cards/0000000000000000000/settings`。
  Lark 先查 scope 再解析实体，因此：无 scope → 99991672（missing）；有 scope →
  200740 实体不存在（ok）。不会创建任何实体。2026-12-11 已对真实 tenant 验证
  missing 分支；ok 分支（200740）已于 2026-12-11 scope 开通后实测确认。
- **严格码映射**：只有 200740 判 ok，其余一律 unknown 并把 code+msg 写进启动
  警告——Lark 侧行为漂移会显形，而不是静默启用/禁用 CardKit。
- **降级而非崩溃**：探测不进 `run_preflight` 的错误列表（那里的错误是致命的）；
  `__main__.py` 在 preflight 通过后调用 `announce_cardkit_capability`，非 ok 只
  `log.warning` 并继续 legacy。`probe_cardkit` 契约“永不 raise”由测试钉住。
- 测试：`tests/test_preflight.py` 新增 16 个用例（含 Phase 0 出口条件
  `test_cardkit_missing_does_not_block_startup`）；全套 25 个通过。

**复测程序（已完成 2026-12-11）**：两轮 spike 已按本节程序执行
（spike #1：创建实体 → 发临时群 → 读回 → G1 legacy PATCH → G2 reply →
流式 → burst → 负例；spike #1 的流式测试被 G1 的 legacy PATCH 污染——它摧毁了
实体元素结构——spike #2 用干净实体重测）。spike 脚本是一次性的
（`$TMPDIR`，按计划不进仓库），需要时按上表格式重建。

**复测记录（2026-12-11，两轮 spike，结论按程序要求写回本节）**

| 复测项 | 结论 |
| --- | --- |
| 创建/发送/读回 | ✅ 创建时预置 `element_id` 被接受；实体发送 → 消息 ok；`user_card_content` 读回原始卡 JSON（schema 2.0，全部 element_id 在位） |
| G1 legacy PATCH | ⛔ **不安全，证伪**：`PATCH /im/v1/messages/:id` 返回 code=0，但实体元素结构被替换（随后 `add_elements` → 300315 "no such element id"），消息显示 legacy 卡体。→ §3.1/§3.4「不混用传输」升级为无例外的硬规则；回退链定稿：同 uuid 重试 → 整卡 PUT → 新实体+新卡 |
| G2 reply with entity | ✅ plain reply 与 in-thread reply 均 code=0（topic 群 / fork 可用 CardKit）。**新发现：实体→消息绑定 1:1** — 同一 card_id 绑第二条消息 → 230099/ext 200780 "card binding biz count over limit"；重复发送实体同码（文档写 300311，实测 200780）。→ 替换实体必须新建实体+发新卡，不存在「重发原实体」的回退 |
| G4b 流式 QPS | ✅ 流式开启中 15 连发 content 更新：15/15 ok，共 8.32s（≈1.8 ops/s，每调用 ~0.55s 网络往返，实际速率受网络限制而非限流），无 QPS 拒绝。Nemo 节流（250ms）远低于 10 ops/s 上限 |
| Q1 整卡 PUT 会重置流式？ | ✅ **会**：PUT 前 streaming 开，PUT 后 content 更新 → 300309。Stage B/C 在整卡 PUT 后必须重开 streaming（Stage A 的 Done PUT 是终态，不受影响） |
| Q2（附加）PUT 保留 element_id / sequence？ | ✅ 保留：PUT 后对原 timeline append 成功、sequence 续用无 300317 |
| patch_element 格式 | ⚠️ 属性必须放 `partial_element`（**JSON 序列化字符串**）；顶层平铺 → 99992402 "field validation failed"。该端点不要求 streaming（错误表无 300309）→ Stage A 状态行路径成立，已端到端验证含读回 |
| update_element_content 成功路径 | ✅ 流式开启下 15 连发全部生效，读回为最后一次内容 |
| 负例 | ✅ 300317 stale sequence 拒绝；200770 uuid 重放（"recently consumed"）→ 同 uuid 重试幂等成立；300309 无流式 content 更新拒绝；double-send 200780 拒绝 |
| 真实 nemo 卡 payload | ✅ `build_turn_card("working")`（config style token、font、collapsible_panel、按钮）create+send ok — Stage A payload 形状有效 |

**解除阻塞步骤（已完成，原判断有误）**：原文称「无公开 API/CLI 可授予应用
scope」——不对。lark-console skill 的 console API（`scopes add
cli_a9583021bef89ed4 1014132` + `version publish`）完成了全流程：
`cardkit:card:write`（ID 1014132）已开通，version 2.0.2 已发布
（Auto-approval: yes），`probe_cardkit` → ok。

---

## 3. 架构设计

### 3.1 核心原则：一张卡，一条路

**传输方式在卡片创建时选定，之后终身不混用。**

- legacy 卡：`message_id` + `PATCH`
- entity 卡：`card_id` + CardKit 操作

禁止在同一张卡上交替使用两种传输——G1 已实测证伪（legacy PATCH 会摧毁实体
元素结构，§2.5 复测记录），此规则无例外。理由是：
Lark 侧的卡片状态是唯一真相，混用会让本地对“卡上现在有什么”的假设与平台不一致；
一旦不一致，任何增量更新都可能覆盖或丢失内容。

### 3.2 数据结构

```python
@dataclass(frozen=True)
class CardRef:
  """A card handle. ``card_id`` empty means a legacy message-backed card."""
  message_id: str
  card_id: str = ""
  sequence: int = 0        # only meaningful for entity cards


class CardEntity:
  """Owns the sequence counter and idempotency keys for one card entity.

  Thread-safe: ``turn_ctx.redraw`` may be called from tool-handler threads.
  """
  def __init__(self, token: str, card_id: str) -> None: ...

  def next_sequence(self) -> int:
    """Strictly increasing, thread-safe. Consumed at send time."""

  def update_whole(self, card: JsonObject) -> None: ...
  def update_content(self, element_id: str, content: str) -> None: ...
  def add_elements(
    self, *, mode: str, target: str, elements: list[JsonObject],
  ) -> None: ...
  def patch_element(self, element_id: str, patch: JsonObject) -> None: ...
  def set_settings(self, settings: JsonObject) -> None: ...
```

重试语义：

- 每个逻辑操作生成一个 `uuid`；**重试复用同一 uuid 和同一 sequence**。
  若首次实际已生效，重试是幂等 no-op；若未生效，重试补上。
- `sequence` 在发送前分配。收到 `300317` 说明有另一个写者或状态已损坏：
  不盲目递增重试，记录日志并把该卡降级为“发新卡”。
- 收到 `200750`（实体过期）同样降级为发新卡。

### 3.3 不变量（实现时必须由测试钉住）

1. **单写者**：一张 entity 卡的 `sequence` 只能由该卡唯一的 `CardEntity` 实例推进。
2. **单调递增**：任何 CardKit 调用的 sequence 都大于此前所有调用。
3. **传输终身制**：`CardRef` 创建后不允许在 legacy / entity 之间切换。
4. **流式状态机**：`off → on(首个文本块) → off(任何卡片交互 / Done / 结构更新之前)`。
5. **最终卡片不丢**：任何传输失败都必须落到“发新卡”，不能静默丢弃 Done/Error。
6. **现有的不变量继续有效**：edge 403 不得触发替换卡；最终卡永不丢弃；
   `stop_task` 单调用点等既有约束不受影响。

### 3.4 回退链

```
组件更新
  → 失败（重试同 uuid 一次）
  → 整卡 PUT /cards/:card_id
  → 失败（200750 / 300317 / 网络）
  → 创建新实体 + 发送新卡（沿用 _replace_card 的 message_id 重定向契约）
  → 若 CardKit 整体不可用
  → legacy PATCH 整卡
```

注意：回退到 legacy 只允许发生在**新卡**上，不允许对已有 entity 卡 PATCH
（G1 已实测证伪：legacy PATCH 摧毁实体元素结构，§2.5——无例外）。

### 3.5 元素 ID 规划

`element_id` 需在卡片内全局唯一，且 `target_element_id` 的校验长度为 1–20 字符。

| element_id | 组件 | 更新方式 |
| --- | --- | --- |
| `status` | markdown，state/rate-limit/compact 提示位 | `PATCH` 属性或 `content` |
| `timeline` | collapsible_panel | `append` 子元素 |
| `step_N` | 时间线条目 | 创建后不再改 |
| `answer` | markdown，答案正文 | `content`（流式） |
| `stop` | button | 属性更新（state） |

ID 由 turn 级别的分配器产生，不能依赖 `build_turn_card()` 每次重新计算；
否则同一元素在两次构建中会拿到不同 ID，增量更新就会找错目标。

### 3.6 流式事件

```python
@dataclass
class AnswerDeltaEvent:
  """A piece of answer text as the model produces it (one token chunk)."""
  delta: str
```

实现与最初草图的差异（2026-12-12）：事件携带**增量**，累计在 agent 侧完成
（`_turn_live_answer`），每个完整 `AnswerEvent` 到达时重置为它的全文——
steer / 多段消息天然被覆盖，不需要 `query_seq`。

- `AnswerEvent` 仍是 Done 卡正文的唯一权威来源。
- `AnswerDeltaEvent` 只用于显示，绝不参与“这一回合回答了什么”的判定。

---

## 4. 分阶段实施

### Phase 0 — 验证 Gate（S）

**交付物**

1. 可丢弃的 spike 脚本（放 `$TMPDIR`，不进仓库）：
   create entity → send 到临时群 → settings 开流式 → content 更新 → settings 关 →
   用 `card_msg_content_type=user_card_content` 读回卡片。
2. 实测记录：每步耗时、payload 大小、错误码；G1–G4 的结论。
3. `nemo/preflight.py` 增加能力探测（只在 CardKit 开启时执行）：
   `cardkit:card:write` 缺失时返回明确错误，由启动逻辑降级而非崩溃。

**出口条件**（2026-12-11 全部满足 ✅）

- ✅ G1–G4 全部有明确结论并写入本文档（§2.4 表 + §2.5 复测记录）。
- ✅ 至少一条线程回复实体卡的结论（G2）：in-thread reply code=0，且实体绑定 1:1。
- ✅ 权限缺失时 legacy 路径可正常启动（`tests/test_preflight.py` 25 用例）。

### Stage A — 传输 + 组件级更新（M–L）

**不引入流式、不打开 partial messages。** 目标：每个事件的最终卡片与今天逐字节等价，
只是网络调用从“整卡 PATCH”变为“组件增量”。

**改动**

| 文件 | 改动 |
| --- | --- |
| `nemo/lark/api.py` | 新增 CardKit 端点封装；错误码映射为类型化异常 |
| `nemo/lark/cardkit.py`（新） | `CardEntity`：sequence/uuid/重试/降级 |
| `nemo/channel.py` | `CardRef`；新增带默认回退的元素级方法 |
| `nemo/lark_channel.py` | 实现 entity 路径；`update_progress_card` 增加按 `card_id` 的 edge 暂停 |
| `nemo/cards.py` | 元素级 builder（status/step/answer/stop）；稳定 element_id |
| `nemo/agent.py` | `_update_working` 分三类：append step / patch status / 整卡结构更新 |
| `nemo/db.py` | `working_state` 增加可空 `card_id` 列（幂等迁移） |

**行为规则**

- 新 step：`add_elements(append, target="timeline")`。
- 状态行变化：`patch_element("status")` 或 `update_content("status")`。
- AskUserQuestion / 按钮结构变化：整卡更新（频率低）。
- 节流：元素级阈值从 1s 降到可配置（默认 250ms），
  通过 `NEMO_CARDKIT_MIN_INTERVAL` 控制；Done/notice 仍 `force=True`。
- rollover：判定逻辑不变，仍按累计卡大小计算。
- Done/Error/Stopped：一次整卡 `PUT`；若实体不可用，发新卡。

**测试**

- `tests/test_cardkit.py`
  - URL / body / sequence 严格递增
  - 重试复用 uuid + sequence
  - `200750` / `300317` 映射到类型化异常并触发降级
  - 并发两次 `next_sequence()` 不重复
- `tests/test_agent.py`
  - 一回合只产生一个 message_id
  - 结构变化走整卡，普通 step 走 append
- **等价性测试**（关键）
  - `test_cardkit_and_legacy_render_the_same_final_card`：
    同一事件序列分别驱动两条传输，最终卡片 dict 完全相等。
- **永久对照**
  - `test_control_mixing_transports_on_one_card_is_rejected`
  - `test_control_without_the_fallback_a_failed_element_update_drops_the_card`

**出口条件**

- 真实群里跑 48 小时，edge 403 发生率为 0。
- 每回合 CardKit 调用数与字节数低于 legacy（日志统计）。
- 等价性测试与全部既有回归绿。

### Stage B — 假流式打字机（已废弃，2026-12-12）

**不要再启用。** 把已经完整的回答在 Done 之前按固定时长“演”一遍，会让用户
多等 4 秒，而用户已经明确拒绝这种做法：一次就到的答案就应该一次显示，
只有真正边生成边推送时才值得做打字机。相关实现（`streaming_mode` 平台
动画 + 停顿 + 定时 patch 循环）已删除，`NEMO_CARDKIT_STREAM_SECONDS` /
`NEMO_CARDKIT_STREAM_PRINT_MS` / `NEMO_CARDKIT_STREAM_SETTLE_SECONDS` /
`NEMO_CARDKIT_STREAM_MODE` 全部失效。

它同时暴露了白闪的根因（2026-12-12 canary，用户录屏逐帧确认）：Dark 模式下
打字结束瞬间整卡纯白约 1 帧（30–40ms）。各种顺序都试过：先 OFF 再立刻 PUT
→ 闪；不发 OFF、靠 PUT 隐式重置 → 闪；OFF 后停 5s 再 PUT → 闪的时刻是 OFF
本身、不是 PUT；`NEMO_CARDKIT_STREAM=0` → 不闪。结论：**客户端在
`streaming_mode` true→false 时对整卡重新上色一帧**，与 Done PUT 机制无关。
所以当前实现也**从不打开 `streaming_mode`**。

### Stage C — 真流式打字机（已实现，Claude）

只有真实到达的文本才被显示，绝不补齐、不定时、不等待：

1. `claude_agent.py:_build_options()` 打开 `include_partial_messages=True`，
   SDK 把 `StreamEvent` 送进 `claude_turn` 的消息循环。
2. `claude_turn._single_turn` 只在 `content_block_delta.text_delta` 时发出
   `AnswerDeltaEvent`（thinking / tool-input delta 丢弃），并把它算作进度；
   `ResultLedger` 的计数逻辑不变（StreamEvent 不是 Result）。两条边界规则：
   `message_start` 之后的第一段文本 delta 带 `reset=True`（新消息**替换**预览，
   否则工具前的叙述会一直粘在流式答案前面）；带 `parent_tool_use_id` 的
   StreamEvent（Task 子代理的 sidechain）整段跳过（那不是主答案）。
3. `agent.py:_on_event` 累加 delta，`reset` 时先清空累加器；按“距上次 ≥120ms
   或新增 ≥40 字符”（先到者为准）调用 `channel.live_turn_answer(ref, 累计文本)`。
   `AnswerEvent` 到达时以完整文本重置累加器并送一次（工具前叙述被最终答案替换）。
4. `LarkChannel.live_turn_answer` 把累计文本以元素属性 PATCH 写到 `answer`
   元素（`" " + 文本`，占位符是单个空格）。同一卡上最多一个 PATCH 在飞行，
   间隔 `NEMO_CARDKIT_PATCH_MS`（默认=下限 100ms，即 Lark 单卡 10 次/秒），
   更快的 delta 被**合并**——下一次携带最新文本，不睡、不丢内容。
5. `stream_turn_answer(ref, 全文)` 在 Done 之前把完整答案再写一次（先 await
   在飞的 PATCH），**没有任何 sleep**；没有 delta 的 adapter（codex /
   opencode / antigravity / 不支持 partial 的网关）就是这一步一次性上屏，
   因为答案本来就是这样到达的。
6. 工作卡刷新（状态、时间线追加、结构整卡 PUT）会把实时文本注入到 diff 两侧，
   所以进度刷新永远不会把正在生长的答案擦成空白。

**风险与规则**

- `230020`（单卡频率上限）与 `300309`（未开流式）、`99991663/99991668`
  （token 过期）一样是**操作级**、非降级：`CardKitRateLimitError` 让实时
  刷新退避 1s 再合并发送，绝不换卡。
- 实时刷新失败（任意异常）只标记该卡停止实时刷新，Done 照常投递——绝不抛错。
- 超过 100000 字符（单元素上限）的回答不做实时刷新，Done 已有文件回退。
- 卡片交互（Stop / picker）调用 `stop_turn_answer_stream` 取消在飞的实时
  PATCH；没有平台流需要关闭。
- **单写者**：CardKit 的 `sequence` 必须严格递增（错序 = `300317` = 降级换卡）。
  实时 PATCH 跑在线程池里，所以任何其他写者在 `_cardkit_apply` 之前先
  `_drain_live_answer` 等在飞的 PATCH 落地；agent 事件串行处理，arm 之后不会
  有第二个实时 PATCH 并发。Done / 错误 / 空答案路径释放实时状态，防止迟到
  PATCH 落在终态卡上。
- **折叠面板用原生组件，且回合中绝不整卡 PUT**。`collapsible_panel.expanded`
  是客户端本地状态，点击无回调，只有服务端重建整卡（整卡 PUT）才会把它重置。
  2026-12-12 用两张诊断卡实测：元素 PATCH（模拟打字机，每段 30 次）与
  `add_elements`（向已展开的面板追加 10 次）都**不会**打断用户展开的面板；
  只有整卡 PUT 会。因此工作卡（entity）渲染原生面板并声明 `expanded:false`
  （用户点击展开），答案写进独立元素、步骤用 append 追加，同时消灭回合内的
  整卡 PUT 触发点：header 标题固定 `"Working..."`（header 变化只能靠 PUT），
  计时移到 status 元素（`entity_status_content(elapsed=…)`，元素 PATCH）。
  结构性变化（answered/pending question 出现）仍走 PUT，会重置面板——接受。
  legacy 工作卡保持 `expanded:true`：它每次刷新整卡 PATCH，且没有点击路由，
  展开是唯一可读的声明。曾实现过 daemon 自管的 `think_toggle` 按钮方案，
  因 Lark 每个按钮点击都转圈（等待回传 RTT，官方无关闭属性）被用户否决回退。
  钉住：`test_the_entity_header_title_never_escalates`、
  `test_the_elapsed_timer_never_costs_a_whole_put`、
  `test_control_a_header_change_would_rebuild_the_card`。
- 该阶段独立开关 `NEMO_CARDKIT_STREAM=0`；`NEMO_CARDKIT_PATCH_MS` 调合并窗口。

**出口条件**

- 临时群目视确认：真流式时文本逐段出现且无白闪；无 delta 时一次性上屏，
  Done 时间不比实际生成晚（`test_control_a_paced_reveal_would_be_observable_as_a_sleep`
  永久钉住“不许 sleep”）。
- Stop 点击在实时刷新中仍然即时生效。

### Stage C — 实现细节与剩余工作

**已实现（Claude）**：`AnswerDeltaEvent`（`turn.py`）、
`include_partial_messages=True`（`claude_agent.py:_build_options`）、
`StreamEvent` → `AnswerDeltaEvent`（`claude_turn._single_turn`，只取
`text_delta`，算 progress）、agent 侧累加与 ≥120ms/≥40 字符节流、
`Channel.live_turn_answer` 的合并 PATCH（`nemo/lark_channel.py`）。
详细顺序见上面「Stage C — 真流式打字机（已实现，Claude）」。

**与最初设计的差异**

- 事件用**增量** `delta` 而不是累计文本 + `query_seq`：累计在 agent 侧完成，
  `AnswerEvent`（每条完整消息）负责重置，天然覆盖 steer / 多段消息；没有引入
  query 序号，因为 ledger 已经用 Result 计数表达了“哪一段属于本回合”。
- 不再需要“query_seq 变化时清空”的机制：每个 `AnswerEvent` 到达时
  `_turn_live_answer = event.text` 重置，下一段 delta 只会拼在新文本之后。
- 不打开 `streaming_mode`（见 Stage B 废弃说明），所以不存在“流式开启时长 /
  按时关闭”的指标。

**剩余工作**

- codex / opencode / antigravity：sidecar 能提供增量事件就接；不能则保持
  “一次性上屏”，这是当前自动行为，不需要额外代码。
- G3 已由测试覆盖（`test_a_text_delta_stream_is_forwarded_as_answer_deltas`、
  `test_control_without_stream_events_the_answer_still_arrives_whole`，
  以及 `tests/test_turn.py` 全部既有 ResultLedger/steer 用例在 partial 流下照常绿）。
- 灰度后的观测量：首个可见文本延迟、实时 PATCH 次数（含被合并的 delta 数）。

**开关**：`NEMO_CARDKIT_STREAM=0` 关闭整个实时呈现（含 Done 前的写入）。

### Phase 4 — 持久化与恢复（S）

- `working_state` 增加 `card_id`；`TurnCardCtx` 增加 `card_id` / `streaming`。
- 重启后 working 卡本就放弃；`card_id` 缺失直接走 legacy，不是错误。
- 只为后续 Monitor/后台卡片的实体化预留，不在本期实现。

### Phase 5 — 验证与观测（M）

- `scripts/e2e_test.py --cardkit`：真实 Lark 跑一回合；
  用 Tier 1 的 `card_msg_content_type=user_card_content` 读回最终卡体并断言内容。
- 指标（日志结构化输出）：
  - 回合内 CardKit 调用次数、总字节数
  - edge 403 次数、progress 刷新丢弃次数
  - 首个可见回答文本的延迟
  - 流式开启时长、是否按时关闭
- 对照：`NEMO_CARDKIT=0` 跑同一 e2e，比较调用量与结果。

---

## 5. 共存与回滚

### 5.1 开关

| 环境变量 | 作用 | 默认 |
| --- | --- | --- |
| `NEMO_CARDKIT` | `0` 强制全量 legacy（含不启用流式） | `1` |
| `NEMO_CARDKIT_STREAM` | 实时答案呈现（真流式；无 delta 时一次性写入） | `1` |
| `NEMO_CARDKIT_PATCH_MS` | 实时刷新的合并窗口（毫秒，下限 100 = Lark 单卡 10 次/秒） | `100` |
| `NEMO_CARDKIT_CHATS` | 允许使用 CardKit 的 chat 白名单（金丝雀） | 空 = 全部 |
| `NEMO_CARDKIT_MIN_INTERVAL` | 元素级节流（秒） | `0.25` |

### 5.2 自动降级

- 启动时权限探测失败 → 整个进程 legacy，`log.warning` 写明缺 `cardkit:card:write`。
- 单卡实体过期 / sequence 错乱 → 该卡降级为发新卡。
- thread / fork / 模板卡 / 230099 兜底路径 → 固定 legacy。

### 5.3 共存约束

- 两条路径共用 `cards.py` 与事件循环，仅传输层分叉；
  这是防止行为漂移的唯一结构性保障。
- 数据库兼容：`card_id` 可空；旧 daemon 忽略新列。
- **禁止**在同一张已发送的卡上混用传输方式（G1 已证伪混用的安全性，无例外）。
- 不允许“运行时悄悄从 CardKit 退回 PATCH 当前卡”；回退必须换卡。

---

## 6. 风险登记册

| 风险 | 概率 | 影响 | 缓解 |
| --- | --- | --- | --- |
| 实体消息不可 PATCH，回退链设计错误 | ~~中~~ ✅已证实 | 高 | G1 实测：legacy PATCH 摧毁实体元素结构 → 回退链定稿为新实体+新卡（§2.5） |
| thread 不支持实体卡 | ~~中~~ ✅已证伪 | 中 | G2 实测：in-thread reply code=0；但绑定 1:1，替换必须新卡（§2.5） |
| 流式中丢弃用户交互反馈 | 中 | 高 | 状态机 + 交互入口集中关闭 + 显式用例 |
| partial 流破坏 ResultLedger | 低 | 极高 | G3 已由 `tests/test_turn.py` 覆盖（StreamEvent 非 Result，计数不变） |
| steer 文本串段 | 中 | 中 | 每个完整 `AnswerEvent` 重置累加器 |
| `cardkit:card:write` 未授权 | 中 | 低 | 自动降级 + preflight 明确报错 |
| 230099 兜底卡无法实体化 | 低 | 低 | 该路径固定 legacy |
| 10 次/秒配额与流式推送冲突 | ~~中~~ ✅已实测无冲突 | 中 | G4b：流式 15 连发 0 拒绝（§2.5）；节流仍参数化（250ms） |
| 流式 10 分钟自动关闭 | 低 | 中 | 超时前主动关闭；超时后按普通更新继续 |
| 双写者导致 sequence 错乱 | 低 | 高 | 单 `CardEntity` + 锁 + 对照测试 |

---

## 7. 开放问题

1. ~~`PUT` 整卡是否会把 `streaming_mode` 重置？~~ **已确认会重置**（Q1）。
   Stage B 仍然显式 OFF（官方收尾顺序 + 交互前置条件），并在 OFF 与 Done PUT
   之间留一个停顿，避免两次重绘挤在同一帧。
2. 关闭流式时，尚未上屏的打字机队列是立即补全还是继续播放？未单独验证；
   Stage B 的做法是**先等打字时长再关**，无论哪种行为都不会在积压未播完时收尾。
2. 关闭流式时，尚未上屏的打字机队列是立即补全还是继续播放？
3. `batch_update` 的单次操作上限与顺序保证。
4. 实体卡在 thread reply 中的 `message_id` 与 `thread_id` 返回形态是否一致。
5. 单卡 10 次/秒在流式模式下是否也被豁免（文档表述有歧义）。

---

## 8. 建议执行顺序

1. Phase 0（半天内可出结论），把 G1–G4 写回本文档。
2. Stage A 单独上线；它在不改变任何用户可见行为的前提下解决 P1，
   失败代价仅是退回 legacy。
3. Stage A 稳定后做 Stage B；这是一个独立的、可目视验证的体验提升。
4. Stage C 最后做，且必须先完成 G3 的测试证明。
