#!/usr/bin/env bash
# End-to-end in CI: onebot-stub (host) -> dsh-onebot + dsh runtime (container, read-only rootfs,
# non-root) -> fake OpenAI-compatible model (host). Then a "Pod restart" with the same /data volume.
# Phase 2 (same /data, BRIDGE_GROUP_UNMENTIONED=judge): group-basics with her judging un-@ messages,
# reminders delivered back to their chat, a duplicated event, a rejected send, and a reminder that
# falls due while everything is down.
# M-663: "remind me in two minutes" seconds after the previous turn: she asks the clock tool for the time.
# M-668: subagent + wait_agent: her summary arrives once although the same turn ends with [SILENT], and
# once (no retry, no fallback) when the step after the summary fails with finish=error.
# M-656 (dsh 0.2.3-alpha.3): an @ whose model requests fail until the bridge's delayed retry, an @ whose
# model route stays down (fallback text), the edit_my_persona MCP handshake, /metrics, and shadow mode.
#
# Usage: e2e/run.sh <image>     (run from adapters/dsh-onebot; needs onebot-stub installed on the host)
set -euo pipefail

IMAGE=${1:?image}
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
WORK=${WORK:-$(mktemp -d)}
DATA="$WORK/data"
export DSH_ONEBOT_TOKEN=e2e-token
mkdir -p "$DATA" "$WORK/out1" "$WORK/out2" "$WORK/out3" "$WORK/out4" "$WORK/out5" "$WORK/out6" "$WORK/out7" "$WORK/out8" "$WORK/out9" "$WORK/out10" "$WORK/out11"
chmod 0777 "$DATA"   # the container runs as uid 10001

python "$HERE/fake_llm.py" --port 4000 --log "$WORK/llm.jsonl" >"$WORK/fake-llm.log" 2>&1 &
LLM_PID=$!
PERSONA_PID=
trap 'kill $LLM_PID $PERSONA_PID 2>/dev/null || true; docker rm -f dsh-onebot >/dev/null 2>&1 || true' EXIT

start_bridge() {   # extra docker run arguments (e.g. -e VAR=value) are passed through
  docker run -d --name dsh-onebot --network host "$@" \
    --read-only --tmpfs /tmp:rw,exec,size=512m --user 10001:10001 \
    -v "$DATA:/data" \
    -e ONEBOT_TOKEN="$DSH_ONEBOT_TOKEN" \
    -e DSH_MODEL=poc-model \
    -e LLM_BASE_URL=http://127.0.0.1:4000/v1 \
    -e LITELLM_API_KEY=sk-e2e-dummy \
    -e LOG_LEVEL=INFO \
    "$IMAGE" >/dev/null
  for i in $(seq 1 180); do
    if curl -fsS http://127.0.0.1:6700/readyz >/dev/null 2>&1; then
      echo "bridge ready after ${i}s"; return 0
    fi
    if [ "$(docker inspect -f '{{.State.Running}}' dsh-onebot)" != "true" ]; then
      echo "bridge container exited"; docker logs dsh-onebot; return 1
    fi
    sleep 1
  done
  echo "bridge not ready after 180s"; docker logs dsh-onebot; return 1
}

run_stub() {   # run_stub <out> [scenario] [extra onebot-stub args...]
  local out=$1 scenario=${2:-$HERE/scenario.yaml}
  shift; [ $# -gt 0 ] && shift
  onebot-stub run --scenario "$scenario" --targets "$HERE/targets.yaml" --out "$out" \
    --wait-ready 60s --linger 30s --window 60s "$@"
}

status=0
start_bridge
run_stub "$WORK/out1" || status=1
python "$HERE/check.py" --scenario "$HERE/scenario.yaml" --report "$WORK/out1/report.json" \
  --llm-log "$WORK/llm.jsonl" --label "first start" --min-requests 3 || status=1

echo "=== restart: remove the container, start again on the same /data (Pod delete) ==="
docker logs dsh-onebot >"$WORK/bridge-1.log" 2>&1 || true
docker rm -f dsh-onebot >/dev/null
: >"$WORK/llm.jsonl"
start_bridge
run_stub "$WORK/out2" || status=1
python "$HERE/check.py" --scenario "$HERE/scenario.yaml" --report "$WORK/out2/report.json" \
  --llm-log "$WORK/llm.jsonl" --label "after restart (same DSH_HOME)" --min-requests 3 || status=1
docker logs dsh-onebot >"$WORK/bridge-2.log" 2>&1 || true

if grep -q "resumed session" "$WORK/bridge-2.log"; then
  echo "sessions resumed after restart:"; grep "resumed session" "$WORK/bridge-2.log"
else
  echo "FAIL: no session was resumed after restart"; status=1
fi
# History survived: the restarted runtime's requests carry the first run's turns.
if python - "$WORK/llm.jsonl" <<'EOF'
import json, sys
reqs = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
ok = any(sum("你好，在吗" in u for u in r["user_texts"]) >= 2 for r in reqs)
print("history carried across restart:", ok)
sys.exit(0 if ok else 1)
EOF
then :; else status=1; fi

# Files are owned by the container user (uid 10001, private modes): read them through sudo.
layout() { (cd "$DATA" && sudo find . -maxdepth 3 | sort | head -80) || true; }
echo "=== DSH_HOME layout after two runs ==="
layout
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  { echo '### DSH_HOME layout'; echo '```'; layout; echo '```';
    echo '### generated.patch.yml'; echo '```json'; sudo cat "$DATA/bridge/generated.patch.yml" || true; echo '```'; } >>"$GITHUB_STEP_SUMMARY"
fi

# ----------------------------------------------------------------------------------------- phase 2
PHASE2=(-e BRIDGE_GROUP_UNMENTIONED=judge -e BRIDGE_JUDGE_DEBOUNCE=2 -e BRIDGE_SEND_RETRY_DELAY=1)
check2() { python "$HERE/check_phase2.py" "$@" || status=1; }

echo "=== phase 2: group-basics with BRIDGE_GROUP_UNMENTIONED=judge (same DSH_HOME) ==="
docker rm -f dsh-onebot >/dev/null
: >"$WORK/llm.jsonl"
start_bridge "${PHASE2[@]}"
run_stub "$WORK/out3" "$ROOT/scenarios/group-basics.yaml" --time-scale 0.5 || status=1
check2 --mode basics --scenario "$ROOT/scenarios/group-basics.yaml" --report "$WORK/out3/report.json" \
  --llm-log "$WORK/llm.jsonl" --label "(judge mode)"
cp "$WORK/llm.jsonl" "$WORK/llm-basics.jsonl"

echo "=== phase 2: reminders back to their chat, duplicated event, rejected send ==="
: >"$WORK/llm.jsonl"
run_stub "$WORK/out4" "$HERE/phase2.yaml" --linger 60s --window 120s || status=1
check2 --mode phase2 --scenario "$HERE/phase2.yaml" --report "$WORK/out4/report.json" --llm-log "$WORK/llm.jsonl"
docker logs dsh-onebot >"$WORK/bridge-3.log" 2>&1 || true
if grep -q "duplicate message event dropped" "$WORK/bridge-3.log"; then
  grep "duplicate message event dropped\|retry 1/\|delivering its reply" "$WORK/bridge-3.log"
else
  echo "FAIL: the bridge did not report dropping the duplicated event"; status=1
fi
cp "$WORK/llm.jsonl" "$WORK/llm-phase2.jsonl"

echo "=== phase 2: a reminder falls due while bridge and dsh are down ==="
: >"$WORK/llm.jsonl"
run_stub "$WORK/out5" "$HERE/restart-reminder.yaml" --linger 5s || status=1
docker logs dsh-onebot >"$WORK/bridge-4.log" 2>&1 || true
docker rm -f dsh-onebot >/dev/null
echo "down at $(date -u +%T); the reminder is due ~40s after it was set"
sleep 50
start_bridge "${PHASE2[@]}"
run_stub "$WORK/out6" "$HERE/restart-reminder-after.yaml" --linger 20s --window 120s || status=1
check2 --mode restart --scenario "$HERE/restart-reminder-after.yaml" --report "$WORK/out6/report.json" \
  --llm-log "$WORK/llm.jsonl"
docker logs dsh-onebot >"$WORK/bridge-5.log" 2>&1 || true
grep "delivering its reply\|resumed session\|no live OneBot" "$WORK/bridge-5.log" || true

echo "=== M-663: remind me in two minutes right after the previous turn (clock tool mcp__clock__now) ==="
: >"$WORK/llm.jsonl"
# The reminder is due 120 s after the clock tool's answer; linger long enough to see it arrive.
run_stub "$WORK/out10" "$HERE/clock.yaml" --linger 170s --window 240s || status=1
check2 --mode clock --scenario "$HERE/clock.yaml" --report "$WORK/out10/report.json" --llm-log "$WORK/llm.jsonl"
docker logs dsh-onebot >"$WORK/bridge-5b.log" 2>&1 || true
if grep -q "clock: now() ->" "$WORK/bridge-5b.log"; then
  grep "clock tool (MCP) listening\|clock: now() ->\|delivering its reply" "$WORK/bridge-5b.log"
else
  echo "FAIL: the bridge did not log a clock tool call"; status=1
fi
curl -fsS http://127.0.0.1:6700/metrics | grep '^dsh_onebot_clock_calls_total' || { echo "FAIL: clock_calls_total missing"; status=1; }
cp "$WORK/llm.jsonl" "$WORK/llm-clock.jsonl"

echo "=== M-668: subagent + wait_agent — the summary arrives once though the turn ends with [SILENT] / finish=error ==="
: >"$WORK/llm.jsonl"
# linger past BRIDGE_FAIL_RETRY_DELAY (30 s) + dsh's own retries (~15 s): a wrong retry or fallback would show up
run_stub "$WORK/out11" "$HERE/subagent.yaml" --linger 60s --window 180s || status=1
docker logs dsh-onebot >"$WORK/bridge-5c.log" 2>&1 || true
check2 --mode subagent --scenario "$HERE/subagent.yaml" --report "$WORK/out11/report.json" --llm-log "$WORK/llm.jsonl" \
  --bridge-log "$WORK/bridge-5c.log"
grep "qq-private-2000[45]\|turn started by" "$WORK/bridge-5c.log" | tail -n 30 || true
cp "$WORK/llm.jsonl" "$WORK/llm-subagent.jsonl"

# ------------------------------------------------------------------------------------------ M-656
check3() { python "$HERE/check_phase3.py" "$@" || status=1; }

echo "=== M-656: @ failures (delayed retry, fallback), edit_my_persona MCP handshake, /metrics ==="
docker rm -f dsh-onebot >/dev/null
mkdir -p "$WORK/persona"
# A committed persona to read back (and, in shadow mode, to compare before/after against a non-empty repo).
(cd "$WORK/persona" && git init -q && printf '我是大肥鱼（e2e 种子人设）。\n' >SOUL.md && git add SOUL.md \
  && git -c user.name=e2e -c user.email=e2e@example.invalid commit -qm "e2e seed persona")
PERSONA_MCP_TOKEN=e2e-persona edit-my-persona --transport http --host 127.0.0.1 --port 8765 \
  --repo-dir "$WORK/persona" >"$WORK/persona.log" 2>&1 &
PERSONA_PID=$!
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:8765/healthz >/dev/null 2>&1 && break; sleep 1; done
# The same MCP row the ai-poc deployment appends through DSH_PATCHES (memory MCP left out).
cat >"$WORK/mcp.patch.yml" <<'EOF'
- insert:
    - id: mcp-persona
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: persona
        transport: streamable-http
        url: http://127.0.0.1:8765/mcp
        headers:
          Authorization: !!js '`Bearer ${process.env.PERSONA_MCP_TOKEN}`'
        startupTimeoutMs: 30000
EOF
chmod 0644 "$WORK/mcp.patch.yml"
: >"$WORK/llm.jsonl"
start_bridge "${PHASE2[@]}" -e BRIDGE_FAIL_RETRY_DELAY=2 -e PERSONA_MCP_TOKEN=e2e-persona \
  -e DSH_PATCHES=/config/mcp.patch.yml -v "$WORK/mcp.patch.yml:/config/mcp.patch.yml:ro"
run_stub "$WORK/out7" "$HERE/phase3.yaml" --linger 60s --window 120s || status=1
curl -fsS http://127.0.0.1:6700/metrics >"$WORK/metrics-7.txt" || { echo "FAIL: /metrics"; status=1; }
docker logs dsh-onebot >"$WORK/bridge-6.log" 2>&1 || true
check3 --mode reliability --scenario "$HERE/phase3.yaml" --report "$WORK/out7/report.json" --llm-log "$WORK/llm.jsonl" \
  --metrics "$WORK/metrics-7.txt" --bridge-log "$WORK/bridge-6.log"
cp "$WORK/llm.jsonl" "$WORK/llm-phase3.jsonl"
grep "finish=error\|trying once more\|fallback" "$WORK/bridge-6.log" || true

echo "=== M-656: shadow mode (BRIDGE_SHADOW=1): nothing sent, decisions recorded, nothing persisted ==="
docker rm -f dsh-onebot >/dev/null
: >"$WORK/llm.jsonl"
# Persona repository (the edit_my_persona sidecar's git repo) before the shadow runs: files + commits.
persona_state() { (cd "$WORK/persona" && { git log --format=%H 2>/dev/null || true; \
  find . -path ./.git -prune -o -type f -print0 | sort -z | xargs -0 -r sha256sum; }) | sha256sum | cut -d' ' -f1; }
PERSONA_BEFORE=$(persona_state)
# Same deployment-style MCP patch as the reliability run: shadow mode must not load it.
start_bridge "${PHASE2[@]}" -e BRIDGE_SHADOW=1 -e PERSONA_MCP_TOKEN=e2e-persona \
  -e DSH_PATCHES=/config/mcp.patch.yml -v "$WORK/mcp.patch.yml:/config/mcp.patch.yml:ro"
# Every addressed event is "missed" by design here; check_phase3 reads the report instead of the exit code.
run_stub "$WORK/out8" "$ROOT/scenarios/group-basics.yaml" --time-scale 0.5 || true
run_stub "$WORK/out9" "$HERE/shadow-writes.yaml" --linger 40s || true
curl -fsS http://127.0.0.1:6700/metrics >"$WORK/metrics-8.txt" || { echo "FAIL: /metrics"; status=1; }
docker logs dsh-onebot >"$WORK/bridge-7.log" 2>&1 || true
sudo cat "$DATA/bridge/shadow.jsonl" >"$WORK/shadow.jsonl" || true
PERSONA_AFTER=$(persona_state)
echo "persona state before/after the shadow runs: $PERSONA_BEFORE / $PERSONA_AFTER"
if [ "$PERSONA_BEFORE" != "$PERSONA_AFTER" ]; then echo "FAIL: shadow mode changed the persona repository"; status=1; fi
if ! grep -q "shadow mode: DSH_PATCHES not loaded" "$WORK/bridge-7.log"; then
  echo "FAIL: the bridge did not report leaving DSH_PATCHES out in shadow mode"; status=1
fi
check3 --mode shadow --scenario "$ROOT/scenarios/group-basics.yaml" --report "$WORK/out8/report.json" \
  --report "$WORK/out9/report.json" --shadow-log "$WORK/shadow.jsonl" --metrics "$WORK/metrics-8.txt" \
  --llm-log "$WORK/llm.jsonl"
cp "$WORK/llm.jsonl" "$WORK/llm-shadow.jsonl"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  { echo '### /metrics after the failure run (dsh_onebot_chat_*, *_total)'; echo '```';
    grep -E '^dsh_onebot_(info|chat_|fallbacks|fail_retries|turns)' "$WORK/metrics-7.txt" || true; echo '```'; } >>"$GITHUB_STEP_SUMMARY"
fi

for f in "$WORK"/bridge-*.log "$WORK"/fake-llm.log "$WORK"/persona.log; do echo "=== $f"; tail -n 200 "$f"; done
exit $status
