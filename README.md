# onebot-stub

可脚本化的 OneBot v11 桩：在运行时 PoC 里代替真实 QQ 号和 NapCat，给多个 agent 运行时（Hermes Agent / OpenClaw / dsh）喂**同一套群聊场景**，录下每个运行时发出的 action，输出「应开口 / 应沉默」对照报告。

- 两种角色：**正向 WS 服务端**（运行时的桥拨进来）和**反向 WS 客户端**（桩拨运行时的桥），按目标配置切换；同一份场景并行回放给多个目标，各自独立录制。
- 协议面：私聊 / 群消息（@ 与不 @、图片段、回复段）、戳一戳、撤回、入群 / 退群、加好友 / 加群请求、周期 heartbeat、lifecycle；常用 action 都有确定性的回执（`status:"ok"`、`retcode:0`、递增 `message_id`、原样回 `echo`）；另有 OneBot HTTP API（`POST /{action}`），给 Hermes 的 cron 投递用。
- 故障注入：回执失败 / `async` / 延迟 / 只记录不回包 / 收到某个 action 就断开、定时断连、停发心跳、重复事件、超大帧、错误 token、带 `Origin` 握手。
- 只比较开口 / 沉默：LLM 的输出文字不可重放，桩侧的输入和回执是确定的。

> 本机不编译不测试；单测只在 GitHub Actions 里跑。本仓库不部署到集群，`deploy/k8s/example.yaml` 只是示例。

## 用法

```bash
pip install .            # 或用镜像 ghcr.io/mouse9527/onebot-stub@sha256:<digest>

onebot-stub validate scenarios/group-basics.yaml --targets examples/targets.yaml

onebot-stub run \
  --scenario scenarios/group-basics.yaml \
  --targets  examples/targets.yaml \
  --out recordings/ \
  --repeat 3 \
  --wait-ready 5m \
  --linger 60s \
  --control 0.0.0.0:8080
# --repeat 3       同一场景跑 3 轮，报告给出每条事件的开口轮数（0 = 一直循环，SIGTERM 时出报告）
# --wait-ready 5m  等所有目标连上（没连上的照样回放，事件记为 event_dropped）
# --linger 60s     每轮最后一条事件后再等 60 秒收迟到的回复
# --control        /healthz 与 /images/<name> 占位图

# 事后重算报告（可换归属窗口）
onebot-stub report recordings/hermes.jsonl recordings/openclaw.jsonl recordings/dsh.jsonl --window 90s
onebot-stub report recordings/*.jsonl --format json -o report.json
onebot-stub report recordings/hermes.jsonl --run all            # 文件里的全部运行（默认只取最近一次）
onebot-stub report recordings/hermes.jsonl --run 20261203T050000Z-1a2b3c
```

`run` 结束后在 `--out` 目录下留下：

| 文件 | 内容 |
|---|---|
| `<target>.jsonl` | 该目标的完整录制：`session_start`、`connect` / `disconnect` / `connect_failed` / `auth_failed`、每个注入的 `event`（或 `event_dropped` 及原因）、每个收到的 `action`（`seq`、参数、echo、回执、回执延迟、触发的故障）、延迟回执的 `action_result`、`fault`、`round_start` / `round_end` |
| `report.md` | 对照报告：指标表（命中、应开口却沉默、应沉默却开口、准确率、首次回复延迟 p50 / p90 / max、未归属 / 待人工、断连次数…）、逐条事件表、判错明细 |
| `report.json` | 同上的结构化版本 |

**多次运行写同一个目录**：录制文件按追加打开（Pod 重启不丢历史），每条记录带本次运行的 `run` id（如 `20261203T050000Z-1a2b3c`）。每次运行的时间、轮次、`message_id` 都从头开始，所以报告严格按 `run` 隔离：事件、reply 段的 `message_id` 查找、归属窗口都只在同一次运行内匹配。`report` 默认只取文件里**最近一次**运行（与 `run` 结束时打印的报告一致，文件里有多次运行时在 stderr 提示）；`--run all` 把各次运行当作更多轮次合并统计，`--run <id>` 取指定一次。`report.md` / `report.json` 每次运行覆盖，只含本次。

**延迟回执**（`do: {delay: …}`）：action 在**收到时**就写入 `action`（`deferred: true`、`sent: null`，回执内容已定），实际发出与否另写一条同 `seq` 的 `action_result`（`sent`、`latency_ms`；运行结束 / 被取消时 `cancelled: true`）。因此延迟比 `--linger` 长、回执还没发出就退出时，这条 action 仍在录制里，报告照常计为开口。

### 时间

- 时间轴（事件的 `at` / `delay`、故障的 `at` / `for` / `delay`、心跳间隔、lifecycle 延迟）乘以 `--time-scale`。默认 1；单测用 0.01 把一分钟的场景压到 0.6 秒。
- 等运行时的时间是真实秒，不缩放：`after_reply` 的 `timeout`、`--linger`、`--wait-ready`、报告的归属窗口 `--window`、重连退避。
- 事件里的 `time` 字段默认取当前时间；场景里写 `base_time: <unix 秒>` 则为「基准 + 时间轴秒」，回放完全可重现。

### 报告怎么归属

每条 `send_private_msg` / `send_group_msg` / `send_msg` / `send_*_forward_msg` 归到一条注入的事件：

1. 消息里有 `reply` 段、且指向桩注入的消息 → 归到那条；
2. 否则归到**同一会话**、发出前 `--window` 秒内最近的一条事件（撤回、`raw` 不参与）；窗口内有多条且期望不同时，标「待人工」；
3. 都没有 → 「未归属的消息」（例如定时任务主动发的消息）。

然后按 `should_reply` 打分：应开口且开口 = 命中；应开口却沉默；应沉默且沉默 = 正确沉默；应沉默却开口。没标 `should_reply` 的事件不计分。**写场景时，期望不同的相邻事件之间留出比回复延迟更长的间隔**（或用 `after_reply`），否则会出现「待人工」。

同一条未 @ 消息在不同运行时的「沉默」含义不同（rays1d 默认群 allowlist 且名单为空等于全拒，社区桥常默认必须 @，dsh 有多档群模式），**各运行时的群策略写进目标的 `notes`**，报告第一行会带上。

## 场景格式

YAML 或 JSON，完整示例见 [`scenarios/group-basics.yaml`](scenarios/group-basics.yaml)、[`scenarios/stability.yaml`](scenarios/stability.yaml)。

```yaml
name: group-basics
bot: {self_id: 10000, nickname: 大肥鱼}   # 桩扮演的 QQ 号（get_login_info 的回答、X-Self-ID）
message_format: array                     # array（段数组）| string（CQ 码）
base_time: now                            # now | unix 秒
heartbeat_interval: 5s                    # 0 = 不发心跳
connection: {lifecycle: true, lifecycle_delay: 0s}   # 连上后发 lifecycle.connect；可延迟或关掉

world:                                    # get_group_info / get_group_member_info / get_friend_list 等从这里答
  groups:
    - group_id: 30003
      name: 测试群
      members:
        - {user_id: 20001, nickname: 阿明, card: "", role: owner}   # owner | admin | member
  friends:
    - {user_id: 20001, nickname: 阿明}
  noop_actions: [set_essence_msg]         # 额外当作「成功、无返回」的 action
  message_id_base: 1000                   # message_id 从 1001 开始递增（注入的与运行时发的共用）

faults: [...]                             # 见「故障注入」

events:
  - id: e1                                # 可省略，默认 e<序号>
    kind: group_message
    user_id: 20001                        # 省略时取群里第一个成员 / 第一个好友
    group_id: 30003                       # 省略时取 world 里第一个群
    segments: [{at: self}, " 帮我查一下"]
    should_reply: true
    at: 2s                                # 距本轮开始
  - id: e2
    kind: group_message
    text: 今天天气不错                     # text: 等价于 segments: [{text: ...}]
    should_reply: false
    delay: 20s                            # 距上一条事件
  - id: e3
    kind: group_message
    segments: [{reply: e1}, {text: "补充一下"}]   # reply 引用本轮 e1 的 message_id
    after_reply: e1                       # 等运行时在 e1 的会话里发出消息后再发（最多等 timeout 秒，超时也发）
    timeout: 90
    delay: 5s
  - {id: e4, kind: recall, ref: e2}                  # 撤回 e2（群 → group_recall，私聊 → friend_recall）
  - {id: e5, kind: repeat, ref: e1}                  # 原样重发 e1 的帧（重复事件）
```

时间：`at`（距本轮开始）、`after: <id>` + `delay`（距某条事件）、`after_reply: <id>` + `delay` + `timeout`、或只写 `delay`（距上一条）；三者只能选一个。事件按列表顺序依次发出。

| kind | 说明 | 字段 |
|---|---|---|
| `group_message` | 群消息 | `group_id` `user_id` `segments` / `text` `mention: true`（在开头加 @自己） |
| `private_message` | 私聊 | `user_id` `segments` / `text` |
| `poke` | 戳一戳（`notice.notify.poke`） | `user_id` `target_id`（默认自己） `group_id`（不写为私聊戳） |
| `recall` | 撤回 | `ref`（一条更早的消息事件）`operator_id` |
| `group_increase` / `group_decrease` | 入群 / 退群 | `group_id` `user_id` `operator_id` `sub_type` |
| `friend_request` / `group_request` | 加好友 / 加群请求 | `user_id` `group_id` `request_comment` `flag` |
| `repeat` | 原样重发一条已发事件 | `ref` |
| `raw` | 任意帧 | `payload`（不能带 `echo`）`pad_bytes`（加一个这么长的 `_pad` 字段，测超大帧） |

段的简写：`"文字"` / `{text: ...}`、`{at: self | all | <QQ号>}`、`{image: <url>}` 或 `{image: {url, file}}`、`{face: <id>}`、`{reply: <事件id 或 message_id>}`，或原样的 `{type: ..., data: {...}}`。

### 回答哪些 action

`get_login_info`、`get_status`、`get_version_info`、`can_send_image` / `can_send_record`、`send_private_msg`、`send_group_msg`、`send_msg`、`send_group_forward_msg` / `send_private_forward_msg` / `send_forward_msg`、`get_forward_msg`、`delete_msg`、`get_msg`、`get_friend_list`、`get_stranger_info`、`get_group_list`、`get_group_info`、`get_group_member_info`、`get_group_member_list`；`set_input_status`、`mark_*_as_read`、`set_msg_emoji_like`、`group_poke` / `friend_poke`、`set_group_*`、`set_*_add_request` 等回「成功、无返回」；`<action>_async` / `_rate_limited` 回 `status:"async"`、`retcode:1`；其它回 `retcode:1404`。参数错误（缺群号、群不存在、消息不存在）回 `retcode:100`。

## 故障注入

```yaml
faults:
  - match: {action: send_group_msg, nth: 2}      # 第 2 次；nth 也可是列表；every: N 表示每 N 次；都不写 = 每次
    do: {retcode: 1200, message: 识别URL失败}     # 回 status:failed（不产生消息）
  - match: {action: send_group_msg, nth: 3}
    do: {status: async}                           # 回 status:async, retcode:1（消息照常记下）
  - match: {action: get_msg}
    do: {drop: true}                              # 只记录、不回包（桥那边 echo 超时）；HTTP API 回 504
  - match: {action: "*", every: 5}
    do: {delay: 8s}                               # 延迟回执（可与 retcode / status 组合）
  - match: {action: delete_msg}
    do: {close: true}                             # 收到就断开这条连接
    targets: [dsh]                                # 只对某些目标生效（所有规则都可加）
  - at: 120s                                      # 每轮第 120 秒
    do: {disconnect: {for: 30s}}                  # 断开全部连接；反向：30 秒内不重连；正向：30 秒内拒绝新连接（503）
  - at: 200s
    do: {stop_heartbeat: {for: 60s}}
```

规则按顺序匹配，第一条命中的生效；计数按目标分开。断连期间要发的事件记为 `event_dropped`（`reason: blocked`），不补发——和真实 NapCat 一样。

握手类故障写在目标配置里：`token_override: wrong`（错误 token）、`origin: http://x`（带 `Origin` 头）。

## 目标配置

```yaml
targets:
  - name: hermes                 # 录制文件名、报告列名
    role: reverse                # 桩拨出去
    url: ws://hermes-poc:8643/onebot/ws
    token_env: HERMES_ONEBOT_TOKEN   # 或 token: ...（不建议写进文件）
    http_listen: 0.0.0.0:3000        # 可选：同时提供 OneBot HTTP API
    client_role: Universal           # X-Client-Role
    headers: {}                      # 额外握手头
    reconnect: {initial: 1s, max: 30s}
    notes: 群策略等说明，报告里显示
  - name: openclaw
    role: forward                # 桩监听，运行时的桥拨进来：/（事件 + API）、/api、/event，以及 HTTP API /{action}
    listen: 0.0.0.0:3001
    token_env: OPENCLAW_ONEBOT_TOKEN
```

鉴权：正向时接受 `Authorization: Bearer <t>` / `Token <t>` 或 `?access_token=<t>`，缺失回 401、错误回 403；反向时桩发 `Authorization: Bearer <t>`、`X-Self-ID`、`X-Client-Role: Universal`、`User-Agent: OneBot/11 onebot-stub/<版本>`，**不发 `Origin`**。事件帧不带 `echo`（各桥都把带 echo 的帧当 API 回包）。

## 与三个运行时的桥连接

完整示例见 [`examples/targets.yaml`](examples/targets.yaml)。

| 运行时 / 桥 | 谁是服务端 | 桩的配置 | 运行时侧配置 | 要点 |
|---|---|---|---|---|
| Hermes · `rays1d/hermes-onebot-adapter` | Hermes（反向 WS 服务端，默认 `0.0.0.0:8643/onebot/ws`） | `role: reverse`，`url: ws://<hermes>:8643/onebot/ws`，`token_env`；cron 投递要 `http_listen: 0.0.0.0:3000` | `ONEBOT_TOKEN`（必填，与桩相同）、`ONEBOT_HTTP_URL=http://onebot-stub:3000`、`ONEBOT_GROUP_POLICY` / `ONEBOT_ALLOWED_GROUPS` | 握手后它立刻调 `get_login_info`（15 s 超时）；`retcode 1` / `async` 当成功；超过 4 MiB 的入站帧丢弃（`stability.yaml` 的 `big`） |
| Hermes · `ShiYioo/hermes-napcat`（备选） | 桩（正向 WS 服务端） | `role: forward`，`listen: 0.0.0.0:3001` | 连 `ws://onebot-stub:3001`，Bearer token | 回包要 `status:"ok"` 或 `retcode==0` |
| OpenClaw · `LSTM-Kirigaya/openclaw-onebot` | 桩（正向）或 OpenClaw（反向），按插件 `ONEBOT_WS_TYPE` | 正向：`role: forward`，`listen: 0.0.0.0:3001` | `ONEBOT_WS_TYPE=forward-websocket`、`ONEBOT_WS_HOST=onebot-stub`、`ONEBOT_WS_PORT=3001`、`ONEBOT_WS_ACCESS_TOKEN`（字段名取自插件 README，部署时核对） | 该桥调用哪些 action 未逐一核实；不支持的会在报告的 action 计数里看到 `retcode 1404` |
| dsh · 自写最小 OneBot 适配器（参考形态：dsh 监听 6700） | dsh（反向 WS 服务端） | `role: reverse`，`url: ws://<dsh>:6700/`（路径以实际适配器为准） | token 与桩相同 | **握手不能带 `Origin`**（IM 套件会 403）；必须周期 heartbeat（用最近事件帧时间判活，`stop_heartbeat` 故障可测 stale） |

## 部署（示例，不在本仓库 apply）

镜像由 CI 在 `main` 上构建并推到 `ghcr.io/mouse9527/onebot-stub`，Actions 的 Summary 里给出 `@sha256:` digest，部署时按 digest 固定。示例清单：[`deploy/k8s/example.yaml`](deploy/k8s/example.yaml)（ConfigMap 放目标配置、Secret 注入 token、`/healthz` 探针、`/images/*` 占位图、只读根文件系统）。PoC 的实际部署由各 PoC 子任务在 `mouse9527/k8s` 里另提 PR。

## 开发

```bash
pip install -e ".[dev]"
ruff check src tests
pytest -q
```

测试（`tests/`）用两个假桥分别扮演反向 WS 服务端和正向 WS 客户端，覆盖正 / 反向握手（token、`X-Self-ID` / `X-Client-Role`、无 `Origin`）、事件构造、action 回执与 echo、HTTP API、场景解析与校验、并行回放与对照报告、各类故障注入与断连恢复、CLI。

参考过的写法（只参考设计，未拷贝代码）：`isyuah/AsaBot` 的 OneBot mock、`rays1d/hermes-onebot-adapter` 的 `tests/conftest.py::FakeNapCat`（`hold_actions` / `fail_actions` 的故障注入思路）、OneBot v11 规范。
