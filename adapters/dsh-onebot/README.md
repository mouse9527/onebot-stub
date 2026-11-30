# dsh-onebot

dsh（DeepSeek Harness，`@deepseek-ai/dsh`）PoC 第一阶段的**最小 OneBot v11 适配器**：把 OneBot 消息送进 dsh，把 dsh 的回复送回 OneBot。

```
NapCat / onebot-stub ──反向 WS──▶ dsh-onebot（OneBot 服务端，:6700）──stdio JSON-RPC──▶ dsh --profile sdk ──▶ LiteLLM
```

- **路线 B（SDK 子进程 + 自写桥）**：用官方 Python SDK `deepseek-harness-sdk` 启动并驱动 `dsh --profile sdk`；不依赖实验性的 IM 子系统。选型理由见本目录所在 PR。
- **dsh 版本**：`deepseek-harness-sdk==0.2.2rc2`，它精确钉住运行时 wheel `deepseek-harness-runtime-bin==0.2.2rc2`（= 上游 tag `dsh-v0.2.2-rc.2`，提交 `ddac967`）。wheel 里是打包好的 `dsh` 单文件可执行程序，**不需要系统 Node.js**。所有发布都是预发布，观察期内不要升级。
- 本机不编译不测试；单测与端到端都在 GitHub Actions（`.github/workflows/dsh-onebot.yml`）。

## 行为（第一阶段）

| 输入 | 处理 |
|---|---|
| 私聊 | 每个好友一个 dsh Session（`qq-private-<QQ>`），一条消息 = 一轮；回复用 `send_private_msg` |
| 群消息 @ 了她 | 每个群一个 Session（`qq-group-<群号>`）；回复用 `send_group_msg`，带 `reply` 段引用原消息 |
| 群消息未 @ | **不唤醒模型**。`BRIDGE_GROUP_UNMENTIONED=context`（默认）时缓存起来，在该群下一次被 @ 时作为「你没被 @ 时群里的消息」一并送入；`ignore` 时直接丢弃 |
| 戳一戳（目标是她） | 视为被叫到，按群 / 私聊各自起一轮 |
| 群撤回 | 从未 @ 缓存里删掉被撤回的那条 |
| 回复为空或以 `[SILENT]` 开头 | 什么也不发 |

同一 Session 的轮次串行；不同 Session 并行。送入 dsh 的文本总以 `[` 开头，**QQ 里发的 `/permission`、`/plan` 等不会被 dsh 当成原生命令**。图片、语音等第一阶段只渲染成占位文字（`[图片]`）。

这是「全量送入」之外的另一种近似：未 @ 的消息进上下文但不花一次模型调用；她只在被叫到时决定开口还是 `[SILENT]`。真正的「每条都由她自己判断开口 / 沉默」（验收项 a）留给第二阶段（dsh IM 子系统的 `inject` 模式或自写 OneBot 适配器）。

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
| `BRIDGE_GROUP_UNMENTIONED` | `context` | `context` / `ignore` |
| `BRIDGE_CONTEXT_MAX` | `30` | 每个群缓存的未 @ 消息条数 |
| `BRIDGE_ALLOWED_GROUPS` | 全部 | 只处理这些群，逗号分隔 |
| `BRIDGE_QUOTE_IN_GROUP` | `true` | 群回复是否带 `reply` 段 |
| `DSH_TELEMETRY_DISABLED` | `1` | 关遥测（适配器也会补上） |
| `TZ` | `Asia/Shanghai`（镜像） | dsh 每轮按进程时区记录时间 |

默认关掉的行（工具根本不注册，调用返回 `UNKNOWN_TOOL`）：`tool-bash`、`tool-pwsh`、`tool-jobs`、`tool-fs`、`tool-fs-search`、`tool-web`、`tool-workflow`、`tool-plugin-manager`、`tool-office`、`skill-office`、`present`、`tool-ask-user`、`tool-skill`、`tool-working-directory`。`tool-cordis` / `tool-document` 只在 web 预设里，sdk 配置里没有这两行。保留：子 agent、定时（`tool-schedule`）、todo、goal。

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
- id: system-prompt          # 仅当设置了 DSH_PERSONA_FILE
  config: {personaPrefix: "<人设文件内容>"}
```

MCP（mem-gw 三工具、`edit_my_persona`）在第一阶段不由适配器生成：用 `DSH_PATCHES` 追加一份 patch（`mcp-manager` / `dsh-mcp-client` 行，格式见上游 `packages/mcp/mcp-client/README.md`），由 M-351 接手时按实际 MCP 地址写。

## 健康检查

- `GET /livez`：进程活着就 200。
- `GET /readyz`：dsh 运行时初始化完成才 200（否则 503）；响应里带 `onebot_connected`。

## 重启与恢复

每个 Session 在本进程里第一次使用时先 `session/resume`（恢复 `$DSH_HOME/sessions/` 里的历史），被拒绝（不存在）才新建；dsh 子进程在一轮中途死掉时，适配器重启运行时并重试这一轮一次。e2e 里验证了「删容器 → 同一 `/data` 再起」后历史还在。

## 部署要点（给 M-351）

- 镜像：本目录 `Dockerfile`；main 分支由 CI 推到 `ghcr.io/mouse9527/onebot-stub/dsh-onebot`，按 Step Summary 里的 digest 固定。
- 端口 `6700`（OneBot 反向 WS + 探针）；非 root（uid 10001）；兼容 `readOnlyRootFilesystem`：只写 `/data`（持久卷，本地卷，单进程独占）和 `/tmp`（emptyDir）。
- `$DSH_HOME` 布局：`profiles/sdk/`（profile 与用户 patch）、`sessions/`（会话日志）、`storages/`（定时等 KV）、`attachments/`、`bridge/generated.patch.yml`、`workspace/`。**同一个 `$DSH_HOME` 同时只能有一个进程**：`replicas: 1` + `Recreate`。
- Secret：`ONEBOT_TOKEN`、`LITELLM_API_KEY`（或 `LLM_API_KEY_ENV` 指定的变量名）。
- 不暴露任何 Web UI（sdk profile 本来就没有）。

## 已知限制

- 未 @ 的群消息不会触发她「自己决定开口」（见上）；戳一戳的发起人只显示 QQ 号。
- 图片不送给模型；合并转发、语音只是占位。
- `session/prompt` 没有取消：单轮超时后适配器不再等，但 dsh 里那一轮会继续跑完。
- dsh 是预发布软件（README 自述会有破坏兼容的变化）；SDK 与运行时版本必须一起升级。
