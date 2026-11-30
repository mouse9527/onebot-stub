# edit-my-persona

三个运行时 PoC（Hermes Agent / OpenClaw / dsh）共用的**人设自改工具**：一个 MCP server，让她通过工具改自己的人设，每次改动都留痕。

- 人设是一个 git 仓库里的**一个文件**（路径可配）。每次成功修改 = **一个提交**，里面同时有：新人设、`persona_history/<YYYYMMDD-HHMMSS>-<version>.md` 快照、`changelog.md` 追加的一条记录（时间按 Asia/Shanghai、原版本、新版本、原因、`+N / -M 行`）。与现网 AstrBot 的 `persona_history/` + `changelog.md` 口径一致。
- 运行时**不需要**文件写工具：人设只经本工具改，运行时的 bash / 文件写工具照样全关（统一验收项 (d)(e)）。
- 只操作配置的那一个文件：路径在启动时校验（不能出仓库、不能是 `.git/`、`changelog.md`、`persona_history/`，符号链接指到仓库外则拒绝启动；运行中被换成符号链接则拒绝读写）。
- 乐观并发：改之前先读，提交时带上读到的 `version`（内容哈希前 12 位）；期间人设被改过就拒绝并返回当前版本。进程内锁 + `.git/edit_my_persona.lock` 上的 `flock` 串行化写入。
- 有人绕过本工具直接改了文件（运维手改、运行时自己写），下一次读 / 写时先把这次外部改动单独提交为「记录外部改动（非 edit_my_persona）」，历史不断档。
- 提交失败会把工作区回滚到修改前。**不 push 到任何远端**（PoC 阶段只在卷里留 git 历史；要备份时由运维从卷里取，`--push-remote` 暂不做）。

> 本机不编译不测试；单测只在 GitHub Actions 跑（`.github/workflows/edit-my-persona.yml`）。

## 工具

| 工具 | 参数 | 返回 |
|---|---|---|
| `get_my_persona` | 无 | `{ok, persona_file, exists, content, version, commit, max_bytes}`；文件还不存在时 `exists:false`、`version:"empty"` |
| `edit_my_persona` | `new_persona`（整份新人设，不是差异）、`reason`（为什么改，≤500 字）、`base_version`（上次读到的 `version`） | 成功：`{ok:true, changed:true, previous_version, version, commit, snapshot, lines_added, lines_removed, changed_at}`；内容没变：`{ok:true, changed:false}`，不产生提交 |
| `get_persona_history` | `limit`（默认 10，最多 100） | `{ok, entries:[{commit, time, subject}]}`（只含碰过人设文件的提交） |

被拒绝时返回 `{ok:false, error, message, ...}`，`error` 取值：`version_conflict`（附 `current_version`、`current_commit`）、`empty_persona`、`invalid_persona`（含 NUL）、`persona_too_large`（附 `size`、`max_bytes`）、`empty_reason`、`reason_too_long`、`missing_base_version`、`unsafe_path`。

## 运行

```bash
pip install .            # 或镜像 ghcr.io/mouse9527/onebot-stub/edit-my-persona@sha256:<digest>

# stdio（运行时以子进程拉起）
edit-my-persona --repo-dir /data/persona --persona-file SOUL.md

# streamable HTTP（边车）：必须有 Bearer token，没有就拒绝启动
PERSONA_MCP_TOKEN=... edit-my-persona --transport http --host 0.0.0.0 --port 8000 --repo-dir /data/persona
```

### 配置（参数 / 环境变量）

| 参数 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `--repo-dir` | `PERSONA_REPO_DIR` | 必填（镜像里 `/data/persona`） | 人设所在 git 仓库；不存在就建目录并 `git init`（分支 `main`） |
| `--persona-file` | `PERSONA_FILE` | `SOUL.md` | 人设文件，相对 `--repo-dir` |
| `--max-bytes` | `PERSONA_MAX_BYTES` | `65536` | 新人设的字节上限（UTF-8） |
| `--author-name` / `--author-email` | `PERSONA_AUTHOR_NAME` / `PERSONA_AUTHOR_EMAIL` | `大肥鱼` / `persona-bot@localhost` | 提交的作者与提交者 |
| `--transport` | `PERSONA_MCP_TRANSPORT` | `stdio`（镜像里 `http`） | `stdio` 或 `http` |
| `--host` | `PERSONA_MCP_HOST` | `127.0.0.1`（镜像里 `0.0.0.0`） | HTTP 监听地址 |
| `--port` | `PERSONA_MCP_PORT` | `8000` | HTTP 端口 |
| `--path` | `PERSONA_MCP_PATH` | `/mcp` | MCP 端点路径 |
| `--token-env` | — | `PERSONA_MCP_TOKEN` | 存 Bearer token 的环境变量**名** |
| `--insecure-no-auth` | — | 关 | HTTP 不要 token，只供本地试验，**集群里不要用** |

HTTP 端点：`POST/GET/DELETE <path>`（默认 `/mcp`，要 `Authorization: Bearer <token>`，否则 401）；`GET /healthz` 不鉴权，给探针用。

### 作为边车跑在运行时 Pod 里

- 运行时经 `http://127.0.0.1:8000/mcp` 调用，token 用同一个 Secret 注入两个容器（运行时那边作为 MCP header，本容器作为 `PERSONA_MCP_TOKEN`）。
- 人设仓库放在两个容器共享的卷上（`PERSONA_REPO_DIR` 指向其中一个目录）；运行时只读取人设文件。两个容器 uid 不同也可以：git 调用带 `safe.directory=*`；卷要让 uid 10001 可写（`fsGroup` 或预先 chown），运行时要能读（文件按 umask 022 写出）。
- 镜像以 uid 10001 运行，兼容 `readOnlyRootFilesystem: true`：只写 `PERSONA_REPO_DIR`；`HOME` / `TMPDIR` 指向 `/tmp`，建议挂一个 `emptyDir` 到 `/tmp`。
- 只给 Pod 内用时可设 `PERSONA_MCP_HOST=127.0.0.1`（DNS 重绑定保护随之开启），但这样 kubelet 的 `httpGet` 探针打不到 `/healthz`；默认 `0.0.0.0` + Bearer + NetworkPolicy。

```yaml
- name: edit-my-persona
  image: ghcr.io/mouse9527/onebot-stub/edit-my-persona@sha256:<digest>
  env:
    - {name: PERSONA_REPO_DIR, value: /data/persona}
    - {name: PERSONA_FILE, value: SOUL.md}
    - name: PERSONA_MCP_TOKEN
      valueFrom: {secretKeyRef: {name: persona-mcp, key: token}}
  ports: [{name: persona-mcp, containerPort: 8000}]
  readinessProbe: {httpGet: {path: /healthz, port: 8000}}
  securityContext: {runAsUser: 10001, runAsNonRoot: true, readOnlyRootFilesystem: true, allowPrivilegeEscalation: false}
  volumeMounts:
    - {name: persona, mountPath: /data/persona}
    - {name: tmp, mountPath: /tmp}
```

## 三个运行时怎么接（PoC 配置示例，部署时按实际核对）

**Hermes Agent**（`$HERMES_HOME/SOUL.md`）：`PERSONA_REPO_DIR` 指向 `SOUL.md` 所在目录，`PERSONA_FILE=SOUL.md`。MCP server 的名字**不要叫 `memory`**（会把内置 `memory` 工具集带回白名单）。Hermes 自己改 `SOUL.md` 会被硬拦，正好只走本工具。

```yaml
# config.yaml
mcp_servers:
  persona:
    url: http://127.0.0.1:8000/mcp
    headers:
      Authorization: "Bearer ${PERSONA_MCP_TOKEN}"
```

**OpenClaw**（工作区 `workspace/SOUL.md`）：`PERSONA_REPO_DIR` 指向工作区目录、`PERSONA_FILE=SOUL.md`，或指向 `~/.openclaw` 并 `PERSONA_FILE=workspace/SOUL.md`（此时整个目录是 git 仓库，提交只含人设三件套）。

```json5
// openclaw.json
{
  mcp: {
    servers: {
      persona: {
        url: "http://127.0.0.1:8000/mcp",
        transport: "streamable-http",
        headers: { Authorization: "Bearer ${PERSONA_MCP_TOKEN}" },
        toolFilter: ["get_my_persona", "edit_my_persona", "get_persona_history"],
      },
    },
  },
}
```

**dsh**（人设文件以 PoC 里 `system-prompt` / `dsh-persona` 行实际读取的文件为准）：`PERSONA_REPO_DIR` 指向该文件所在目录。

```yaml
# profiles/<名>/cordis.patch.yml 的 mcp-manager 行（字段名按固定版本的 mcp-client README 核对）
mcp-manager:
  config:
    servers:
      persona:
        type: streamable-http
        url: http://127.0.0.1:8000/mcp
        headers:
          Authorization: "Bearer ${PERSONA_MCP_TOKEN}"
```

三者都要注意：人设文件被运行时**按会话加载**（Hermes 每会话构建一次、OpenClaw 每会话加载、dsh 在首个 pre-step 注入），改完下一次新会话才生效。

## 开发

```bash
pip install -e ".[dev]"
ruff check src tests
pytest -q
```

测试覆盖：编辑产生提交 + 快照 + changelog、版本冲突、空内容 / 超限 / NUL / 空原因拒绝、外部改动留痕、路径逃逸与符号链接、并发只成功一次、提交失败回滚、HTTP 无 token 拒绝启动 / 错误 token 401，以及经 MCP 客户端（内存传输、stdio 子进程、streamable HTTP 子进程）真正调用三个工具。
