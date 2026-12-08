import json

import pytest

from dsh_onebot.config import DEFAULT_DISABLED_ROWS, Settings


def env(**extra):
    base = {"ONEBOT_TOKEN": "t", "DSH_HOME": "/data", "DSH_MODEL": "poc-model"}
    base.update(extra)
    return base


def test_defaults_and_validation():
    s = Settings.from_env(env())
    s.validate()
    assert (s.listen_host, s.listen_port, s.ws_path) == ("0.0.0.0", 6700, "/onebot/v11/ws")
    assert s.workspace == "/data/workspace"
    assert s.provider == "litellm"
    assert s.disabled_rows == list(DEFAULT_DISABLED_ROWS)
    assert s.group_unmentioned == "context"
    with pytest.raises(ValueError, match="ONEBOT_TOKEN"):
        Settings.from_env({"DSH_HOME": "/d", "DSH_MODEL": "m"}).validate()
    with pytest.raises(ValueError, match="DSH_HOME"):
        Settings.from_env({"ONEBOT_TOKEN": "t", "DSH_MODEL": "m"}).validate()


def test_env_overrides():
    s = Settings.from_env(env(ONEBOT_LISTEN="127.0.0.1:7000", ONEBOT_PATH="/", BRIDGE_ALLOWED_GROUPS="1, 2",
                              BRIDGE_GROUP_UNMENTIONED="ignore", DSH_DISABLED_ROWS="", DSH_PATCHES="/a.yml,/b.yml"))
    assert (s.listen_host, s.listen_port, s.ws_path) == ("127.0.0.1", 7000, "/")
    assert s.allowed_groups == {1, 2}
    assert s.group_unmentioned == "ignore"
    assert s.disabled_rows == []
    assert s.extra_patches == ["/a.yml", "/b.yml"]
    with pytest.raises(ValueError):
        Settings.from_env(env(BRIDGE_GROUP_UNMENTIONED="all"))


def test_patch_rows_litellm_route(tmp_path):
    persona = tmp_path / "persona.md"
    persona.write_text("你是大肥鱼。", encoding="utf-8")
    s = Settings.from_env(env(DSH_HOME=str(tmp_path), LLM_BASE_URL="http://litellm:4000/v1",
                              LLM_MODELS="poc-model,other", DSH_PERSONA_FILE=str(persona)))
    rows = s.patch_rows()
    route = rows[0]["config"]["providers"]["litellm"]
    assert rows[0]["id"] == "llm-pi-ai"
    assert route["baseURL"] == "http://litellm:4000/v1"
    assert route["apiKeyEnv"] == "LITELLM_API_KEY"
    assert route["compat"] == {"supportsDeveloperRole": False, "maxTokensField": "max_tokens"}
    assert [m["id"] for m in route["models"]] == ["poc-model", "other"]
    assert {"id": "agent-default-model", "config": {"provider": "litellm", "model": "poc-model"}} in rows
    assert {"id": "tool-bash", "disabled": True} in rows
    assert {"id": "system-prompt", "config": {"personaPrefix": "你是大肥鱼。"}} in rows
    path = s.write_patch()
    assert path == tmp_path / "bridge" / "generated.patch.yml"
    assert json.loads(path.read_text(encoding="utf-8")) == rows


CLOCK_ROW = {"insert": [{"id": "mcp-clock", "name": "@deepseek-ai/dsh-mcp-client", "config": {
    "serverName": "clock", "transport": "streamable-http", "url": "http://127.0.0.1:6701/mcp", "startupTimeoutMs": 30000}}]}


def test_no_route_without_base_url():
    rows = Settings.from_env(env(DSH_DISABLED_ROWS="")).patch_rows()
    assert rows == [{"id": "agent-default-model", "config": {"provider": "litellm", "model": "poc-model"}}, CLOCK_ROW]


def test_clock_tool_row():
    # M-663: on by default, and kept in shadow mode (it only reads the clock)
    s = Settings.from_env(env())
    assert (s.clock, s.clock_host, s.clock_port, s.clock_time_zone) == (True, "127.0.0.1", 6701, "Asia/Shanghai")
    assert CLOCK_ROW in s.patch_rows()
    assert CLOCK_ROW in Settings.from_env(env(BRIDGE_SHADOW="1")).patch_rows()
    # dsh's own time-context row is left alone (default refresh interval)
    assert not [r for r in s.patch_rows() if r.get("id") == "time-context"]
    assert not [r for r in Settings.from_env(env(BRIDGE_CLOCK="false")).patch_rows() if "insert" in r]
    s = Settings.from_env(env(BRIDGE_CLOCK_LISTEN="0.0.0.0:7001", BRIDGE_CLOCK_TIME_ZONE="UTC"))
    assert (s.clock_url(), s.clock_time_zone) == ("http://127.0.0.1:7001/mcp", "UTC")
    with pytest.raises(ValueError, match="BRIDGE_CLOCK_TIME_ZONE"):
        Settings.from_env(env(BRIDGE_CLOCK_TIME_ZONE="Mars/Olympus"))
