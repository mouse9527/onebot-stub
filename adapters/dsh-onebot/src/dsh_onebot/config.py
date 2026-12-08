"""Settings from environment variables, and the generated dsh profile patch."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import clock

# Rows of the shipped `sdk` profile (dsh-base + sdk-app bundle layers, dsh-v0.2.3-alpha.3 = 841f76d)
# whose tools must not exist for her: shell, file read/write/search, background jobs, web, workflow/PTC,
# the model-callable plugin manager, Office / document tools, runtime inspection (`tool-cordis`), file
# presentation, interactive questions (nobody can answer them in QQ) and skills. `disabled: true` drops
# the row, so the tool is never registered and a call returns UNKNOWN_TOOL.
#
# Changes against rc.2 (rechecked for M-656): `tool-office` became `tool-document`; `tool-working-directory`
# is gone from dsh-base; the sdk profile gained `tool-cordis` (+ its `cordis-host-runner` service) and the
# recommendation layer (`action-cards`, `creation-recommendations`, `plugin-recommendations`), which appends
# card blocks to final answers -- text that would otherwise reach the chat. Rows that do not exist are not
# listed: a patch row has to target an existing row.
DEFAULT_DISABLED_ROWS: tuple[str, ...] = (
    "tool-bash",
    "tool-pwsh",
    "tool-jobs",
    "tool-fs",
    "tool-fs-search",
    "tool-web",
    "tool-workflow",
    "tool-plugin-manager",
    "tool-document",
    "skill-office",
    "present",
    "tool-ask-user",
    "tool-skill",
    "tool-cordis",
    "action-cards",
    "creation-recommendations",
    "plugin-recommendations",
)

#: Rows also disabled in shadow mode: tools whose effect outlives the turn. A reminder she creates while
#: shadowing would fire after the shadow phase (``tool-schedule``). Persona and memory MCP tools are kept out
#: by not loading DSH_PATCHES at all (see ``Settings.active_patches``).
SHADOW_DISABLED_ROWS: tuple[str, ...] = ("tool-schedule",)

#: What she says when an addressed turn still fails after the delayed retry (BRIDGE_FALLBACK_TEXT).
DEFAULT_FALLBACK_TEXT = "刚刚走神了，等下再回你"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.replace("\n", ",").split(",") if item.strip()]


def _listen(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"listen address must be host:port, got {value!r}")
    return host, int(port)


@dataclass
class Settings:
    # OneBot side: we are the reverse-WS server; the OneBot implementation (or the stub) dials in.
    listen_host: str = "0.0.0.0"
    listen_port: int = 6700
    ws_path: str = "/onebot/v11/ws"
    token: str = ""
    action_timeout: float = 30.0

    # dsh side.
    dsh_home: str = ""
    workspace: str = ""
    profile: str = "sdk"
    dsh_bin: str | None = None
    extra_patches: list[str] = field(default_factory=list)
    provider: str = "litellm"
    model: str = ""
    max_tokens: int | None = None
    llm_base_url: str = ""
    llm_api_key_env: str = "LITELLM_API_KEY"
    llm_api: str = "openai-completions"
    llm_models: list[str] = field(default_factory=list)
    disabled_rows: list[str] = field(default_factory=lambda: list(DEFAULT_DISABLED_ROWS))
    persona_file: str | None = None
    initialize_timeout: float = 120.0
    run_timeout: float = 300.0

    # Bridge policy.
    group_unmentioned: str = "context"  # context | ignore | judge
    context_max: int = 30
    allowed_groups: set[int] | None = None
    quote_in_group: bool = True
    # judge: un-@ group messages are batched per group and handed to her as one turn after this many
    # quiet seconds (or once judge_max_batch are pending); she replies or answers [SILENT].
    judge_debounce: float = 3.0
    judge_max_batch: int = 20
    # Outbound sends: an explicit OneBot failure (status=failed, e.g. retcode 1200) is retried this many
    # times, send_retry_delay seconds apart (doubling); with no live connection a send waits up to
    # send_wait seconds for the OneBot side to reconnect.
    send_retries: int = 2
    send_retry_delay: float = 2.0
    send_wait: float = 60.0
    # The same OneBot event delivered again within this many seconds is handled once.
    dedup_ttl: float = 600.0
    # Forward the reply of turns the bridge did not start (scheduled reminders, subagent results) to
    # the chat their Session belongs to.
    forward_unsolicited: bool = True
    # An addressed turn (@, poke, private) whose model requests failed after dsh's own retries
    # (finish=error, or the run raised) is run once more after fail_retry_delay seconds; if that fails
    # too she answers fallback_text instead (empty = say nothing).
    fail_retry_delay: float = 30.0
    fallback_text: str = DEFAULT_FALLBACK_TEXT
    # Shadow mode: read only. Every turn runs as usual, but nothing is sent to the chat; what she would
    # have done (speak / silent / error / fallback, and her draft) is appended to shadow_log as JSONL.
    # Nothing she does may outlive the shadow phase either: DSH_PATCHES (the deployment's MCP rows, i.e.
    # edit_my_persona and memory writes) is not loaded, only shadow_patches, which must contain read-only
    # tools or isolated targets; SHADOW_DISABLED_ROWS are disabled on top of disabled_rows.
    shadow: bool = False
    shadow_log: str = ""
    shadow_patches: list[str] = field(default_factory=list)
    # Stuck detection (metrics only): a chat whose oldest unanswered input is older than this many
    # seconds counts as stalled.
    stall_after: float = 600.0
    # Clock tool (M-663): a read-only MCP server on loopback offering `now` (mcp__clock__now), loaded in
    # shadow mode too. dsh itself tells the model the time at most once per 10 minutes per Session.
    clock: bool = True
    clock_host: str = "127.0.0.1"
    clock_port: int = 6701
    clock_time_zone: str = "Asia/Shanghai"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        s = cls()
        if env.get("ONEBOT_LISTEN"):
            s.listen_host, s.listen_port = _listen(env["ONEBOT_LISTEN"])
        s.ws_path = env.get("ONEBOT_PATH", s.ws_path) or s.ws_path
        s.token = env.get("ONEBOT_TOKEN", "")
        if env.get("ONEBOT_ACTION_TIMEOUT"):
            s.action_timeout = float(env["ONEBOT_ACTION_TIMEOUT"])

        s.dsh_home = env.get("DSH_HOME", "")
        s.workspace = env.get("DSH_WORKSPACE", "") or (str(Path(s.dsh_home) / "workspace") if s.dsh_home else "")
        s.profile = env.get("DSH_PROFILE", s.profile) or s.profile
        s.dsh_bin = env.get("DSH_BIN") or None
        s.extra_patches = _list(env.get("DSH_PATCHES"))
        s.provider = env.get("DSH_PROVIDER", s.provider) or s.provider
        s.model = env.get("DSH_MODEL", "")
        if env.get("DSH_MAX_TOKENS"):
            s.max_tokens = int(env["DSH_MAX_TOKENS"])
        s.llm_base_url = env.get("LLM_BASE_URL", "")
        s.llm_api_key_env = env.get("LLM_API_KEY_ENV", s.llm_api_key_env) or s.llm_api_key_env
        s.llm_api = env.get("LLM_API", s.llm_api) or s.llm_api
        s.llm_models = _list(env.get("LLM_MODELS")) or ([s.model] if s.model else [])
        if "DSH_DISABLED_ROWS" in env:
            s.disabled_rows = _list(env["DSH_DISABLED_ROWS"])
        s.persona_file = env.get("DSH_PERSONA_FILE") or None
        if env.get("DSH_INITIALIZE_TIMEOUT"):
            s.initialize_timeout = float(env["DSH_INITIALIZE_TIMEOUT"])
        if env.get("DSH_RUN_TIMEOUT"):
            s.run_timeout = float(env["DSH_RUN_TIMEOUT"])

        mode = (env.get("BRIDGE_GROUP_UNMENTIONED") or s.group_unmentioned).strip().lower()
        if mode not in {"context", "ignore", "judge"}:
            raise ValueError(f"BRIDGE_GROUP_UNMENTIONED must be context, ignore or judge, got {mode!r}")
        s.group_unmentioned = mode
        if env.get("BRIDGE_JUDGE_DEBOUNCE"):
            s.judge_debounce = float(env["BRIDGE_JUDGE_DEBOUNCE"])
        if env.get("BRIDGE_JUDGE_MAX_BATCH"):
            s.judge_max_batch = max(1, int(env["BRIDGE_JUDGE_MAX_BATCH"]))
        if env.get("BRIDGE_SEND_RETRIES"):
            s.send_retries = max(0, int(env["BRIDGE_SEND_RETRIES"]))
        if env.get("BRIDGE_SEND_RETRY_DELAY"):
            s.send_retry_delay = float(env["BRIDGE_SEND_RETRY_DELAY"])
        if env.get("BRIDGE_SEND_WAIT"):
            s.send_wait = float(env["BRIDGE_SEND_WAIT"])
        if env.get("BRIDGE_DEDUP_TTL"):
            s.dedup_ttl = float(env["BRIDGE_DEDUP_TTL"])
        s.forward_unsolicited = _bool(env.get("BRIDGE_FORWARD_UNSOLICITED"), True)
        if env.get("BRIDGE_FAIL_RETRY_DELAY"):
            s.fail_retry_delay = max(0.0, float(env["BRIDGE_FAIL_RETRY_DELAY"]))
        if "BRIDGE_FALLBACK_TEXT" in env:
            s.fallback_text = env["BRIDGE_FALLBACK_TEXT"].strip()
        s.shadow = _bool(env.get("BRIDGE_SHADOW"), False)
        s.shadow_patches = _list(env.get("BRIDGE_SHADOW_PATCHES"))
        s.shadow_log = env.get("BRIDGE_SHADOW_LOG", "") or (str(Path(s.dsh_home) / "bridge" / "shadow.jsonl") if s.dsh_home else "")
        if env.get("BRIDGE_STALL_AFTER"):
            s.stall_after = float(env["BRIDGE_STALL_AFTER"])
        if env.get("BRIDGE_CONTEXT_MAX"):
            s.context_max = int(env["BRIDGE_CONTEXT_MAX"])
        groups = _list(env.get("BRIDGE_ALLOWED_GROUPS"))
        s.allowed_groups = {int(g) for g in groups} if groups else None
        s.quote_in_group = _bool(env.get("BRIDGE_QUOTE_IN_GROUP"), True)
        s.clock = _bool(env.get("BRIDGE_CLOCK"), True)
        if env.get("BRIDGE_CLOCK_LISTEN"):
            s.clock_host, s.clock_port = _listen(env["BRIDGE_CLOCK_LISTEN"])
        if env.get("BRIDGE_CLOCK_TIME_ZONE", "").strip():
            s.clock_time_zone = env["BRIDGE_CLOCK_TIME_ZONE"].strip()
        try:
            ZoneInfo(s.clock_time_zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"BRIDGE_CLOCK_TIME_ZONE must be an IANA time zone, got {s.clock_time_zone!r}") from exc
        return s

    def validate(self) -> None:
        problems = []
        if not self.token:
            problems.append("ONEBOT_TOKEN is required (the OneBot side must authenticate)")
        if not self.dsh_home:
            problems.append("DSH_HOME is required (the SDK never falls back to ~/.dsh)")
        if not self.model:
            problems.append("DSH_MODEL is required")
        if self.llm_base_url and not self.llm_models:
            problems.append("LLM_MODELS (or DSH_MODEL) must name at least one model for the LLM route")
        if problems:
            raise ValueError("; ".join(problems))

    # ------------------------------------------------------------------ dsh profile patch

    def active_patches(self) -> list[str]:
        """Extra patch files for this run: BRIDGE_SHADOW_PATCHES in shadow mode, DSH_PATCHES otherwise."""
        return list(self.shadow_patches if self.shadow else self.extra_patches)

    def active_disabled_rows(self) -> list[str]:
        rows = list(self.disabled_rows)
        if self.shadow:
            rows += [r for r in SHADOW_DISABLED_ROWS if r not in rows]
        return rows

    def patch_rows(self) -> list[dict]:
        """Cordis patch rows for this deployment (applied after the profile and $DSH_HOME layers).

        A patch replaces a targeted row's whole ``config``; rows we do not name keep the
        shipped value.
        """
        rows: list[dict] = []
        if self.llm_base_url:
            route: dict = {
                "displayName": self.provider,
                "apiKeyEnv": self.llm_api_key_env,
                "api": self.llm_api,
                "baseURL": self.llm_base_url,
                "models": [{"id": m} for m in self.llm_models],
            }
            if self.llm_api == "openai-completions":
                # Gateways such as LiteLLM reject the `developer` role and `max_completion_tokens`.
                route["compat"] = {"supportsDeveloperRole": False, "maxTokensField": "max_tokens"}
            rows.append({"id": "llm-pi-ai", "config": {"providers": {self.provider: route}}})
        if self.model:
            rows.append({"id": "agent-default-model", "config": {"provider": self.provider, "model": self.model}})
        for row in self.active_disabled_rows():
            rows.append({"id": row, "disabled": True})
        if self.clock:
            # Part of the generated patch, so shadow mode (which drops DSH_PATCHES) keeps it: it only reads the clock.
            rows.append({"insert": [{
                "id": "mcp-clock",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": clock.SERVER_NAME,
                    "transport": "streamable-http",
                    "url": self.clock_url(),
                    "startupTimeoutMs": 30000,
                },
            }]})
        if self.persona_file:
            persona = Path(self.persona_file).read_text(encoding="utf-8")
            rows.append({"id": "system-prompt", "config": {"personaPrefix": persona}})
        return rows

    def clock_url(self) -> str:
        host = "127.0.0.1" if self.clock_host in ("", "0.0.0.0") else self.clock_host
        return f"http://{host}:{self.clock_port}{clock.PATH}"

    def write_patch(self) -> Path:
        """Write the generated patch under $DSH_HOME/bridge/ (JSON is valid YAML)."""
        target = Path(self.dsh_home) / "bridge" / "generated.patch.yml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.patch_rows(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return target
