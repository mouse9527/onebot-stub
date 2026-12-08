# dsh-onebot

dsh（DeepSeek Harness，`@deepseek-ai/dsh`）PoC 的**最小 OneBot v11 适配器**：把 OneBot 消息送进 dsh，把 dsh 的回复送回 OneBot。第一阶段（M-362）打通收发；第二阶段（M-426）加上「未 @ 由她自己判断开口」、定时任务回到原聊天、事件去重、发送失败重试；第三阶段（M-656，真号验证前置）升到 dsh 0.2.3-alpha.3，加上 @ 失败补发 / 兜底、影子模式、「卡死但探针绿」的 `/metrics`。

```
NapCat / onebot-stub ──反向 WS──▶ dsh-onebot（OneBot 服务端，:6700）──stdio JSON-RPC──▶ dsh --profile sdk ──▶ LiteLLM
```

- **路线 B（SDK 子进程 + 自写桥）**：用官方 Python SDK `deepseek-harness-sdk` 启动并驱动 `dsh --profile sdk`；不依赖实验性的 IM 子系统。选型理由见本目录所在 PR。
- **dsh 版本**：`deepseek-harness-sdk==0.2.3a3`，它精确钉住运行时 wheel `deepseek-harness-runtime-bin==0.2.3a3`（= 上游 tag `dsh-v0.2.3-alpha.3`，提交 `841f76d`）。wheel 里是打包好的 `dsh` 单文件可执行程序，**不需要系统 Node.js**。所有发布都是预发布；SDK 与运行时必须一起升级。上一版（0.2.2-rc.2，`ddac967`）的镜像见部署清单里的回滚 digest。
- 0.2.3a3 的 SDK 相对 rc.2 只多了可选参数（`resume_session(options)`、`run(time_zone=)`），本适配器不用它们；新增的是 SDK 把运行时 stderr 逐行打到日志 `deepseek_harness.runtime`（INFO）。
- 本机不编译不测试；单测与端到端都在 GitHub Actions（`.github/workflows/dsh-onebot.yml`）。

## 行为

| 输入 | 处理 |
|---|---|
| 私聊 | 每个好友一个 dsh Session（`qq-private-<QQ>`），一条消息 = 一轮；回复用 `send_private_msg` |
| 群消息 @ 了她 | 每个群一个 Session（`qq-group-<群号>`）；回复用 `send_group_msg`，带 `reply` 段引用原消息 |
| 群消息未 @ | 按 `BRIDGE_GROUP_UNMENTIONED`：`context`（默认）**不唤醒模型**，缓存起来，在该群下一次被 @ 时作为「你没被 @ 时群里的消息」一并送入；`ignore` 直接丢弃；**`judge`（第二阶段）**：按群攒一批（安静 `BRIDGE_JUDGE_DEBOUNCE` 秒或攒满 `BRIDGE_JUDGE_MAX_BATCH` 条），作为单独一轮交给她，**由她自己决定**接话还是回 `[SILENT]`；接话时引用这批的最后一条。攒批期间有人 @ 她或戳她，这批先单独交给她判断，再处理那次 @（同一 Session 串行，各自引用各自回应的消息） |
| 戳一戳（目标是她） | 视为被叫到，按群 / 私聊各自起一轮 |
| 群撤回 | 从还没送出的未 @ 缓存里删掉被撤回的那条 |
| 回复为空或以 `[SILENT]` 开头 | 什么也不发 |
| 一轮里回答了不止一次（M-668） | 一轮进行中到达的输入（子 agent 发来的消息、「子 agent 已结束」通知、到点的提醒）会插进这一轮的下一步，所以一轮可以有好几步各自给出回答（不带工具调用的助手消息）。**这一轮所有非 `[SILENT]` 的回答按顺序都发**，只有第一条引用原消息；紧挨着重复的同一句只发一次；某一步回 `[SILENT]` 只表示这一步不补充，**不会吞掉同一轮里更早的回答**。跟工具调用一起出现的文字是过程中的旁白，不发（除非整轮没有任何一步给出回答，才沿用最后一条文字）。见下「子 agent 汇总」 |
| 同一事件重复投递 | `BRIDGE_DEDUP_TTL` 秒内只处理一次（消息按类型 + 群 + 发送者 + `message_id` + `time` 识别，其它事件按整帧） |
| 发送被 OneBot 拒绝（`status: failed`，如 retcode 1200） | 原样重发，最多 `BRIDGE_SEND_RETRIES` 次，间隔 `BRIDGE_SEND_RETRY_DELAY` 秒起翻倍；超时没回执的**不重发**（可能已经发出去了）；没有连接时最多等 `BRIDGE_SEND_WAIT` 秒等 OneBot 重连 |
| 不是桥发起的一轮（定时任务到点、后台子 agent 结束后唤醒） | 适配器跟踪运行时的会话事件，这一轮结束后把她的回复发到这个 Session 对应的聊天（群 / 私聊）；`[SILENT]` 不发。见下「定时任务回到原聊天」 |
| 被叫到的一轮（@、戳一戳、私聊）失败 | 见下「@ 失败补发 / 兜底」：等 `BRIDGE_FAIL_RETRY_DELAY` 秒原样再试一次，仍失败回 `BRIDGE_FALLBACK_TEXT` |
| `BRIDGE_SHADOW=1` | 只读不发：照常跑每一轮，但什么都不发到聊天里，把「她本来会怎么做」写进影子日志。见下「影子模式」 |

同一 Session 的轮次串行；不同 Session 并行。送入 dsh 的文本总以 `[` 开头，**QQ 里发的 `/permission`、`/plan` 等不会被 dsh 当成原生命令**。图片、语音等第一阶段只渲染成占位文字（`[图片]`）。

`context` 是「全量送入」之外的另一种近似：未 @ 的消息进上下文但不花一次模型调用；她只在被叫到时决定开口还是 `[SILENT]`。验收项 (a)「群里未 @ 的消息由她自己判断开口 / 沉默」用 `judge`：每批未 @ 消息花一次模型调用。

## @ 失败补发 / 兜底（M-656）

dsh 自己先按 `llm-retry` 重试模型请求（`llm-pi-ai` 路由没配 `retryPolicy` 时为默认的 normal 模式：对 503 / 限流 / 超时等最多重试 5 次，退避 0.5 s 起、最长 10 s，约 15 秒）。重试用完这一轮以 `finish=error` 结束，此时 SDK 给的文本是诊断信息，**从不发到聊天里**。之后：

| 这一轮 | 处理 |
|---|---|
| 被叫到（@、戳一戳、私聊），`finish=error` 或运行抛异常（如运行时连续两次断开） | 记 WARNING；**持有该 Session 的锁**等 `BRIDGE_FAIL_RETRY_DELAY` 秒（默认 30），把同一提示词末尾加一行「（上一条刚才没能回复出去，这是重试。）」再跑一次；成功就照常回复（带引用）；仍失败就回 `BRIDGE_FALLBACK_TEXT`（默认「刚刚走神了，等下再回你」，引用原消息；设为空串则不回） |
| 被叫到，单轮超时（`DSH_RUN_TIMEOUT`） | 不再重试（一次超时已经花掉了整个时间预算），直接回兜底句 |
| 未 @ 的 judge 批次失败 | 不重试、不兜底（沉默本来就是合法回答），记 WARNING `silent (finish=error, judge turn error)` |
| 任何一轮以 `finish=error` 结束，但失败那一步之前她已经写完了回答（M-668：汇总写好，回应「子 agent 已结束」通知的那一步模型请求重试耗尽） | **照常发已写完的回答**（规则同「一轮里回答了不止一次」，只算已完成的步骤回答，不沿用最后一条文字），不重试、不兜底；记 WARNING `turn ended with finish=error ... after N completed answer(s); sending them, no retry or fallback`。dsh 把失败的请求记成 `assistant/attempt`、从不记成 `assistant/message`，所以这些回答都是完整的。这一轮在 `turns_total` 里仍记 `outcome="error"`、计入 `error_streak` |
| 定时提醒等非桥发起的轮 | 运行时自己的轮，桥只转发结果；以 `finish=error` 结束时只转发已写完的步骤回答（不转发工具调用旁的旁白） |

失败的那一轮的提示词留在 dsh 会话历史里，所以重试那轮她能看到两遍同一条消息（第二遍标明是重试）。

## 影子模式（M-656，`BRIDGE_SHADOW=1`）

给 S0「只读不发」用：桥照常连 OneBot、照常把消息交给她、照常跑每一轮（**照常花模型调用**），但**不调用任何 `send_*`**（只剩连接时的 `get_login_info`），定时提醒的回复也不转发。每个决定追加一行 JSON 到 `BRIDGE_SHADOW_LOG`（默认 `$DSH_HOME/bridge/shadow.jsonl`，文件权限 0600）：

```json
{"t": 1765170000.123, "time": "2026-12-08T13:00:00+08:00", "chat": "qq-group-30003", "kind": "mention",
 "decision": "speak", "draft": "她本来要发的话", "quote": "1234", "input": "[QQ 群 30003]\n阿明(20001) 对你说: …",
 "finish": "completed", "attempt": 1}
```

- `kind`：`mention` / `poke` / `private` / `judge`（未 @ 批次）/ `unsolicited`（定时提醒等，另带 `triggers`）。
- `decision`：`speak`（`draft` 是她要发的话）/ `silent`（`[SILENT]` 或空）/ `error`（未 @ 批次失败）/ `fallback`（被叫到的一轮两次都失败，`draft` 是兜底句）。
- 一轮发了不止一条时，每条一行 `speak`，另带 `part`（如 `"1/2"`）。
- `input` 是桥交给她的原文（含群友昵称、QQ 号和消息内容），**是聊天数据**：只留在运行时自己的卷上，拿出来打分或分享前先脱敏。文件不轮转（S0 预计 1–2 天）。
- 已知差异：她的草稿照常进入 dsh 会话历史，所以影子期间她「以为」自己说过这些话；切回正常模式前要不要清会话由验证方案决定。

**影子模式不留持久改动**（审查第 2 条）：影子期间她能用的工具只能是只读的，或者写到隔离的目标。

- `DSH_PATCHES` **不加载**（部署方的 MCP 行就在这里：`edit_my_persona` 人设边车和记忆的 `memory_add` / `memory_update`），启动时记一条 WARNING `shadow mode: DSH_PATCHES not loaded (…)`。所以默认影子轮除了只读的取时间工具 `mcp__clock__now`（在生成的 patch 里，见下「取时间工具」）**没有别的 MCP 工具**：改不了人设，也读写不了记忆。
- 需要给影子轮挂工具时用 `BRIDGE_SHADOW_PATCHES`（替代 `DSH_PATCHES`），里面**只能**放只读工具或隔离的写入目标（例如指向人设仓库副本的边车、独立的记忆实例）。这由部署方保证，适配器不检查 patch 内容。
- 额外关掉 `tool-schedule`（`SHADOW_DISABLED_ROWS`）：影子期间设的提醒会在影子结束后真的触发。子 agent、todo、goal 只影响本会话，保留。
- 人设仍按 `DSH_PERSONA_FILE` 只读地进 system prompt，所以影子轮的口吻和正常一致；少了记忆检索，草稿可能比正式模式少一些「记得的事」，打分时考虑这一点。
- e2e（`e2e/shadow-writes.yaml`）验证：影子模式下即使配置了人设 MCP，交给模型的工具里也没有任何 `mcp__*` 和 `schedule_create`；让她改人设时她拿不到工具；前后比对人设仓库（文件和提交）不变。

## 监控：「卡死但探针绿」（M-656，`GET /metrics`）

`/livez`、`/readyz` 只说明进程活着、dsh 运行时初始化过；一个每轮都挂住或每次模型请求都失败的运行时探针照样是绿的。`/metrics`（与 OneBot 同端口 6700，Prometheus 文本格式，不鉴权）按会话（`chat` = `qq-group-<群号>` / `qq-private-<QQ>`）给出：

| 指标 | 类型 | 含义 |
|---|---|---|
| `dsh_onebot_chat_received_total` | counter | 会交给她处理的输入数（@、戳、私聊、judge 模式下的未 @ 消息；`context` / `ignore` 模式的未 @ 消息不算） |
| `dsh_onebot_chat_pending` | gauge | 还没被**回答**的输入数。回答 = 她决定沉默，或她的回复已被 OneBot 确认发出（影子模式下 = 草稿已记录）。失败 / 超时的轮不算；**回复生成了但一直发不出去也不算**（审查第 1 条）。**按每一轮实际带的输入记账**：一次沉默的 judge 只回答它自己那批消息，不会把之前发送失败的 @ 一起清掉；只有一条被 OneBot 确认发出的回复会顺带结清同会话里更早的、回复已丢失的输入（会话已恢复发送，丢失的回复不会重发，仍记在 `sends_total{result="failed"}` 里）。被撤回、或因缓存满被挤掉的未 @ 消息不再计入 |
| `dsh_onebot_chat_oldest_pending_seconds` | gauge | 最早那条未回答的输入等了多久（0 = 没有） |
| `dsh_onebot_chat_stalled` | gauge | 上一项超过 `BRIDGE_STALL_AFTER` 秒（默认 600）为 1 |
| `dsh_onebot_chat_error_streak` | gauge | 连续以 `finish=error` 结束的轮数（任一完成的轮清零） |
| `dsh_onebot_chat_awaiting_reply_seconds` | gauge | 距上次真的发出消息后的第一条输入过了多久；**一次都没发出去过时从第一条输入起算**（0 = 没有在等的） |
| `dsh_onebot_chat_last_{received,turn_end,replied}_timestamp_seconds` | gauge | 最后一次收到输入 / 最后一次完成一轮 / 最后一次真的发出消息的时间；**会话第一次有输入起就输出，0 = 从未**，所以首条回复发出前面板也有数据 |
| `dsh_onebot_turns_total{kind,outcome}` | counter | 每轮结果：`replied` / `silent` / `error` / `failed` / `timeout`（重试那一次另计一轮） |
| `dsh_onebot_fail_retries_total{result}`、`dsh_onebot_fallbacks_total` | counter | 延迟重试的结果、兜底句次数 |
| `dsh_onebot_sends_total{result}` | counter | 发送：`ok` / `failed`（明确被拒且重试用完）/ `unknown`（超时没回执）/ `no_connection` |
| `dsh_onebot_clock_calls_total` | counter | 取时间工具 `mcp__clock__now` 被调用的次数 |
| `dsh_onebot_events_total{post_type,kind}`、`dsh_onebot_duplicates_total`、`dsh_onebot_unsolicited_total{result}`、`dsh_onebot_shadow_records_total{decision}` | counter | 收到的事件、去重丢掉的、非桥发起的轮、影子记录 |
| `dsh_onebot_dsh_ready`、`dsh_onebot_onebot_connected`、`dsh_onebot_info{version,sdk,runtime,shadow,group_unmentioned}` | gauge | 状态与版本 |

面板：[`grafana/dsh-onebot.json`](grafana/dsh-onebot.json)（导入时选 Prometheus 数据源）。实测「回复一直发不出去」用桩场景 [`scenarios/send-fails.yaml`](../../scenarios/send-fails.yaml)（所有 `send_*` 回 retcode 1200，约 12 分钟，跨过默认 600 s 阈值；用法见文件头）。**只上面板，不配告警**（M-655 已定）。judge 模式下多数轮本来就是沉默，所以「收到了但很久没回复」只作参考，判断卡死看 `stalled` 和 `error_streak`。指标都在内存里，Pod 重启清零。`finish=error` 的日志级别是 WARNING。

## 第二阶段：为什么不是 IM 子系统（dsh 0.2.2-rc.2 的限制）

> **0.2.3-alpha.3 复核（M-656）：结论不变，转发适配器保留。** alpha.3 确实带了 IM 子系统（`packages/experimental/im`、`im-bundle`，`inject` 投递、托管会话、`im_*` 工具），但：① 它是 Satori 平台适配器体系，上游只有飞书 / Lark 和 **QQ 官方机器人**（`im-adapter-qq`，要 QQ 开放平台应用 + 网关权限，默认关闭）两个适配器，**没有 OneBot v11 / NapCat 适配器**，接不上我们的 NapCat；② `im-bundle` 不随运行时 wheel 发布，要 `dsh plugin add` 另装（需要联网装 npm 包，与只读根文件系统 + 出站只放 LiteLLM 冲突）；③ SDK 线协议没有新增 `inject` 之类的方法（0.2.3a3 的 SDK 与 rc.2 相比只多了 `resume_session(options)` 和 `run(time_zone=)`）。所以本适配器继续走 SDK 子进程 + 自写桥，定时提醒照旧由适配器转发。要用原生 `im_*` 得自己写一个 Satori OneBot 适配器插件（TypeScript），不在本阶段范围。


dsh 的 IM 子系统（`@deepseek-ai/dsh-im` / `dsh-im-bundle`，带 `inject`、托管会话、`im_*` 工具）**在 0.2.2-rc.2 里不存在**：上游 tag `dsh-v0.2.2-rc.2`（`ddac967`）到 `dsh-v0.2.3-alpha.2` 都没有 `packages/experimental/im*`，第一次出现在 `dsh-v0.2.3-alpha.3`（`841f76d`）。观察期内版本固定在 rc.2，所以第二阶段仍走 SDK 线协议，按 rc.2 实际能做到的来：

| 要求 | rc.2 里能怎么做 | 本适配器 |
|---|---|---|
| 未 @ 用 `inject` 只入队不唤醒 | 运行时内部有 `agent.inject()`，但 SDK 线协议只暴露 `session/prompt` / `session/query`（都是 followup，会唤醒） | 做不到「入队不唤醒」。`judge` 模式把未 @ 消息成批交给她判断（每批一次模型调用），消息全部进会话历史；`context` 模式仍可选（不唤醒、但她无法在未 @ 时主动开口） |
| 定时到点回到原 IM 会话 | 定时提醒以 `source.kind=schedule` 的 user 消息投进**创建它的那个 Session**（`target=this_session`），运行时把该 Session 的所有事件作为 `session.event` 通知推给 SDK 客户端 | 兜底：「订阅会话通知后转发」。每个运行时进程一条不过滤的订阅（在进程启动前注册，启动时补投的提醒也收得到），按轮（`turn/start` … `turn/end`）看这一轮消费了什么输入：消费了桥的提示词（总以 `[QQ ` 开头）的轮由桥自己回复；只消费了别的输入（定时提醒、子 agent 结果）的轮，结束后把这一轮的回答（规则同上「一轮里回答了不止一次」）发到 `qq-group-<群号>` / `qq-private-<QQ>` 对应的聊天 |
| 定时那一轮 `im_*` 工具还在 | rc.2 没有 `im_*` 工具 | 做不到。她不能在定时那一轮里自己调用发送工具；改为她的回复文本由适配器转发（和对话轮一样） |
| 重启后会话恢复（托管会话） | `session/resume` 恢复历史；停机期间到点的提醒在下次启动、SDK 初始化后由运行时自己恢复 Session 并投递（「只投最近一次错过的」） | 对话 Session 第一次使用时先 `resume`；停机期间到点的提醒照常转发（发送时最多等 `BRIDGE_SEND_WAIT` 秒等 OneBot 连上）。e2e 里验证 |

已知边界：

- 只有 `target=this_session` 的定时任务能回到聊天；`new` / `new_once` 会新开一个不属于任何聊天的 Session，它的输出只留在 dsh 会话日志里（日志 `not a chat Session`）。
- 桥的提示词和定时提醒被同一轮消费时（提醒恰好在桥的一轮开始前到达），这一轮算桥的，只回一条。
- 桥的一轮结束后、同一 Session 紧接着跑的提醒轮由转发路径单独发；桥自己只回它那一轮的回复（不会把提醒的回复当成自己的）。
- 定时提醒文本对她可见的是 dsh 固定的 `[SCHEDULE REMINDER] …` 框架加上她当时写的 `prompt`；她要在回复里写清楚提醒的是谁。

## 子 agent 汇总（M-668）

ai-poc 在 dsh 0.2.3-alpha.3 上回归 6.2 (d) 时，她派子 agent、`wait_agent` 等它、写好了汇总，汇总却没发出去。原因是 alpha.3 改了子 agent 结果的投递方式：

| | 0.2.2-rc.2 | 0.2.3-alpha.3 |
|---|---|---|
| 子 agent 交回结果 | 一条 `subagent-settled` 通知，结束语内联在里面 | 子 agent 先用 `send_message` 发给父会话（`agent-message` 转发），结束后再来一条 `subagent-settled` 通知（「结束语已省略」） |
| 父会话那一轮 | 一步：读通知 → 汇总，轮结束 | 第 3 步读转发 → 汇总；结束通知在这一步进行中到达，插进第 4 步，她回 `[SILENT]` |
| 旧适配器 | 发最后一条 = 汇总 ✓ | 发最后一条 = `[SILENT]`，汇总被吞 ✗ |

适配器现在按上表「一轮里回答了不止一次」的规则取回复，不 fork dsh。走到这种情况时桥会记一行 INFO：`<session>: her last step was silent ('[SILENT]'); sending the 1 earlier answer(s) of this turn`。

e2e 的 `e2e/subagent.yaml` 按真实那一轮的形状和时序走（假模型让子 agent 用 `send_message` 回报，汇总那一步故意慢于子 agent 结束，使结束通知落在同一轮的下一步），断言：`subagent` / `wait_agent` / `send_message` 各调用一次，结束通知作为单独输入被回 `[SILENT]`，桥日志里出现上面那行，汇总送达私聊**恰好一次**。

同一场景里还有一条「汇总写好之后，回应结束通知的那一步模型一直 503」（`SUBAGENT-ERR`，私聊 20005；dsh 重试约 15 秒后这一轮以 `finish=error` 结束），断言：汇总送达**恰好一次**，桥没有延迟重试、没有发兜底句，桥日志里有上面那行 WARNING。

## 取时间工具（M-663）

dsh 只靠 `time-context` 行告诉模型现在几点：每个模型步骤前追加一条时间读数，但距本会话上一条读数不到 10 分钟（`refreshIntervalMs` 默认 600000）就不给。群聊一密，大多数轮次她都不知道现在几点，「两分钟后提醒我」就建不起来。dsh 0.2.3-alpha.3 没有现成的取时间工具，SDK 也不能注册客户端工具，所以适配器自己提供一个：

- 一个只读的 MCP 服务器（Streamable HTTP，只回 JSON，不开 SSE、不建会话），监听 `BRIDGE_CLOCK_LISTEN`（默认 `127.0.0.1:6701`，只在 Pod 内回环上）的 `/mcp`，在 dsh 启动前起好；
- 一个工具 `now`，在 dsh 里叫 `mcp__clock__now`，没有参数，返回 `BRIDGE_CLOCK_TIME_ZONE`（默认 `Asia/Shanghai`）的当前时间，例如：

  ```
  现在是 2026-12-08（星期二）18:00:05，Asia/Shanghai（UTC+08:00）。
  {"now": "2026-12-08T18:00:05+08:00", "date": "2026-12-08", "time": "18:00:05", "weekday": "星期二", "time_zone": "Asia/Shanghai", "utc_offset": "+08:00", "unix": 1796724005}
  ```
- 服务器的 `instructions`（dsh 原样加进系统提示，不改人设文件）：「需要知道现在几点时先调用它」，比如「X 分钟后提醒我」「几点提醒我」、问今天几号星期几；按它返回的时间算，不要猜，也不要让对方报时间；
- 生成的 patch 里 `insert` 一条 `@deepseek-ai/dsh-mcp-client` 行（`serverName: clock`）。它不在 `DSH_PATCHES` 里，所以**影子模式也有**（只读，不会留下任何改动）；
- `dsh_onebot_clock_calls_total` 记调用次数，日志 `clock: now() -> <时间>`。

`time-context` 行保持 dsh 默认，不改。e2e 的 `e2e/clock.yaml` 在上一轮回复后约 2 秒请求「两分钟后提醒我」，断言她调用了 `mcp__clock__now`、`schedule_create` 的到点时间 = 工具返回的时间 + 120 秒、提醒回到原私聊；影子 e2e 断言这个工具在影子模式下也能用。关掉：`BRIDGE_CLOCK=false`。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `ONEBOT_TOKEN` | —（必填） | OneBot 侧必须带 `Authorization: Bearer <token>` 或 `?access_token=` |
| `ONEBOT_LISTEN` | `0.0.0.0:6700` | 监听地址 |
| `ONEBOT_PATH` | `/onebot/v11/ws` | 反向 WS 路径（`/` 也接受） |
| `DSH_HOME` | `/data`（镜像） | dsh 的全部持久状态；必须是持久卷 |
| `DSH_WORKSPACE` | `$DSH_HOME/workspace` | agent 的工作目录 |
| `DSH_MODEL` | —（必填） | 模型 id（LiteLLM 里的模型名） |
| `DSH_PROVIDER` | `litellm` | provider 路由名 |
| `LLM_BASE_URL` | — | 设了就生成一条 `llm-pi-ai` 路由（OpenAI 兼容，例如 `http://litellm.<ns>:4000/v1`） |
| `LLM_API_KEY_ENV` | `LITELLM_API_KEY` | 路由从哪个环境变量取 key（key 本身用 Secret 注入这个变量） |
| `LLM_MODELS` | `DSH_MODEL` | 路由上声明的模型，逗号分隔 |
| `DSH_DISABLED_ROWS` | 见下 | 要关掉的 Cordis 行，逗号分隔；设为空串表示一个都不关 |
| `DSH_PERSONA_FILE` | — | 人设文件，内容写进 `system-prompt.personaPrefix`（进程启动时读一次） |
| `DSH_PATCHES` | — | 额外的 patch 文件，逗号分隔，排在生成的 patch 之后 |
| `DSH_RUN_TIMEOUT` | `300` | 单轮超时（秒）。超时的轮次不回复；SDK 没有单会话中断，所以桥会重启 dsh 运行时来终止它，确认旧调用结束后才处理同会话的下一条；此时其它会话进行中的轮次会在新运行时上重试一次 |
| `BRIDGE_GROUP_UNMENTIONED` | `context` | `context` / `ignore` / `judge`（第二阶段验 (a) 用 `judge`） |
| `BRIDGE_CONTEXT_MAX` | `30` | 每个群缓存的未 @ 消息条数 |
| `BRIDGE_JUDGE_DEBOUNCE` | `3` | `judge`：群里安静多少秒后把这批未 @ 消息交给她 |
| `BRIDGE_JUDGE_MAX_BATCH` | `20` | `judge`：攒到这么多条立即交给她 |
| `BRIDGE_ALLOWED_GROUPS` | 全部 | 只处理这些群，逗号分隔（也限制定时回复能发到哪些群） |
| `BRIDGE_QUOTE_IN_GROUP` | `true` | 群回复是否带 `reply` 段 |
| `BRIDGE_SEND_RETRIES` | `2` | 发送被明确拒绝后的重试次数 |
| `BRIDGE_SEND_RETRY_DELAY` | `2` | 第一次重试前等几秒（之后翻倍） |
| `BRIDGE_SEND_WAIT` | `60` | 没有 OneBot 连接时，一条回复最多等几秒 |
| `BRIDGE_DEDUP_TTL` | `600` | 重复事件识别窗口（秒） |
| `BRIDGE_FORWARD_UNSOLICITED` | `true` | 是否把非桥发起的轮（定时提醒等）的回复发到聊天 |
| `BRIDGE_FAIL_RETRY_DELAY` | `30` | 被叫到的一轮失败后，等几秒再试一次 |
| `BRIDGE_FALLBACK_TEXT` | `刚刚走神了，等下再回你` | 再试仍失败（或超时）时回的话；空串 = 不回 |
| `BRIDGE_SHADOW` | `false` | 影子模式：只读不发，决定写进影子日志 |
| `BRIDGE_SHADOW_LOG` | `$DSH_HOME/bridge/shadow.jsonl` | 影子日志路径 |
| `BRIDGE_SHADOW_PATCHES` | —（无） | 影子模式下**代替** `DSH_PATCHES` 加载的 patch，只能含只读工具或隔离的写入目标 |
| `BRIDGE_STALL_AFTER` | `600` | `dsh_onebot_chat_stalled` 的阈值（秒） |
| `BRIDGE_CLOCK` | `true` | 是否给她取时间工具 `mcp__clock__now`（见上「取时间工具」） |
| `BRIDGE_CLOCK_LISTEN` | `127.0.0.1:6701` | 取时间工具的 MCP 监听地址（只给同 Pod 的 dsh 用，不进 Service） |
| `BRIDGE_CLOCK_TIME_ZONE` | `Asia/Shanghai` | 取时间工具返回的时区（IANA 名，非法值启动即报错） |
| `DSH_TELEMETRY_DISABLED` | `1` | 关遥测（适配器也会补上） |
| `TZ` | `Asia/Shanghai`（镜像） | dsh 每轮按进程时区记录时间 |

默认关掉的行（工具根本不注册，调用返回 `UNKNOWN_TOOL`；按 alpha.3 的 sdk profile 重核，M-656）：`tool-bash`、`tool-pwsh`、`tool-jobs`、`tool-fs`、`tool-fs-search`、`tool-web`、`tool-workflow`、`tool-plugin-manager`、`tool-document`、`skill-office`、`present`、`tool-ask-user`、`tool-skill`、`tool-cordis`、`action-cards`、`creation-recommendations`、`plugin-recommendations`。保留：子 agent、定时（`tool-schedule`）、todo、goal。

相对 rc.2 的变化（上游 `packages/bundle/{base,sdk-app}/cordis.patch.yml`，`ddac967` → `841f76d`）：

| 行 | 变化 | 处理 |
|---|---|---|
| `tool-office` | 改名为 `tool-document`（`document_render` / `document_convert` / `document_recalculate`） | 关 `tool-document` |
| `tool-working-directory` | 从 dsh-base 删除 | 不再列出（patch 行必须指向存在的行） |
| `tool-cordis`（+ 服务 `cordis-host-runner`） | sdk profile 新增：只读的运行时 API 检查工具 | 关 `tool-cordis`；服务行本身不注册工具，保留 |
| `action-cards`、`creation-recommendations`、`plugin-recommendations` | sdk profile 新增：在最终回答末尾附「推荐卡片」块（给 SDK 客户端渲染） | 全关：否则卡片块会随回复文本发进 QQ |
| `mcp-manager` | sdk profile 新增（MCP 服务器集群管理） | 不关；我们仍用 `DSH_PATCHES` 插入 `dsh-mcp-client` 行（e2e 里验证了 `edit_my_persona` 握手） |
| `upstream-skills`、`cli-account`、`deepseek-auth`、`agent-preset-registry`（默认关）、`tool-registry-*`（原 `tool-executor-*`） | 新增 / 改名的服务行 | 不注册模型工具，不动 |

e2e 把实际交给模型的工具列表打在 Step Summary 里，并对照黑名单（shell、文件、网页、workflow、插件管理、Office / document、cordis、推荐卡片）断言。

启动时适配器把上面的配置写成 `$DSH_HOME/bridge/generated.patch.yml`（JSON 写法，YAML 兼容）并用 `--patch` 传给 dsh，例如：

```yaml
- id: llm-pi-ai
  config:
    providers:
      litellm:
        displayName: litellm
        apiKeyEnv: LITELLM_API_KEY
        api: openai-completions
        baseURL: http://litellm:4000/v1
        models: [{id: poc-model}]
        compat: {supportsDeveloperRole: false, maxTokensField: max_tokens}
- id: agent-default-model
  config: {provider: litellm, model: poc-model}
- {id: tool-bash, disabled: true}
- {id: tool-fs, disabled: true}
# ……其余关掉的行
- insert:                    # 取时间工具（M-663）；BRIDGE_CLOCK=false 时不生成
    - id: mcp-clock
      name: '@deepseek-ai/dsh-mcp-client'
      config: {serverName: clock, transport: streamable-http, url: http://127.0.0.1:6701/mcp, startupTimeoutMs: 30000}
- id: system-prompt          # 仅当设置了 DSH_PERSONA_FILE
  config: {personaPrefix: "<人设文件内容>"}
```

MCP（mem-gw 三工具、`edit_my_persona`）在第一阶段不由适配器生成：用 `DSH_PATCHES` 追加一份 patch（`mcp-manager` / `dsh-mcp-client` 行，格式见上游 `packages/mcp/mcp-client/README.md`），由 M-351 接手时按实际 MCP 地址写。

## 健康检查

- `GET /livez`：进程活着就 200。
- `GET /readyz`：dsh 运行时初始化完成才 200（否则 503）；响应里带 `onebot_connected`。
- `GET /metrics`：Prometheus 指标，见上「监控」。

## 重启与恢复

每个 Session 在本进程里第一次使用时先 `session/resume`（恢复 `$DSH_HOME/sessions/` 里的历史），被拒绝（不存在）才新建；dsh 子进程在一轮中途死掉时，适配器重启运行时并重试这一轮一次。e2e 里验证了「删容器 → 同一 `/data` 再起」后历史还在。

## 部署要点（给 M-351）

- **M-656 升级（rc.2 → alpha.3）的部署、抓取放行、面板、停写备份和回滚以运维执行卡为准**：`mouse9527/k8s` 仓库 [`deployment/ai-poc/runbook-m656.md`](https://github.com/mouse9527/k8s/blob/master/deployment/ai-poc/runbook-m656.md)（k8s#566）。本节只列镜像本身的约束。

- 镜像：本目录 `Dockerfile`；main 分支由 CI 推到 `ghcr.io/mouse9527/onebot-stub/dsh-onebot`，按 Step Summary 里的 digest 固定。
- 端口 `6700`（OneBot 反向 WS + 探针 + `/metrics`）；非 root（uid 10001）；兼容 `readOnlyRootFilesystem`：只写 `/data`（持久卷，本地卷，单进程独占）和 `/tmp`（emptyDir）。
- `$DSH_HOME` 布局：`profiles/sdk/`（profile 与用户 patch）、`sessions/`（会话日志）、`storages/`（定时等 KV）、`attachments/`、`bridge/generated.patch.yml`、`bridge/shadow.jsonl`（仅影子模式）、`workspace/`。**同一个 `$DSH_HOME` 同时只能有一个进程**：`replicas: 1` + `Recreate`。
- Secret：`ONEBOT_TOKEN`、`LITELLM_API_KEY`（或 `LLM_API_KEY_ENV` 指定的变量名）。
- 不暴露任何 Web UI（sdk profile 本来就没有）。

## 已知限制

- `context` 模式下未 @ 的群消息不会触发她「自己决定开口」；`judge` 模式每批未 @ 消息花一次模型调用。戳一戳的发起人只显示 QQ 号。
- 第二阶段做不到的项和原因见上「第二阶段：为什么不是 IM 子系统」。
- 图片不送给模型；合并转发、语音只是占位。
- `session/prompt` 没有取消：单轮超时后适配器不再等，但 dsh 里那一轮会继续跑完。
- dsh 是预发布软件（README 自述会有破坏兼容的变化）；SDK 与运行时版本必须一起升级。
