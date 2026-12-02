#!/usr/bin/env bash
# End-to-end in CI: onebot-stub (host) -> dsh-onebot + dsh runtime (container, read-only rootfs,
# non-root) -> fake OpenAI-compatible model (host). Then a "Pod restart" with the same /data volume.
# Phase 2 (same /data, BRIDGE_GROUP_UNMENTIONED=judge): group-basics with her judging un-@ messages,
# reminders delivered back to their chat, a duplicated event, a rejected send, and a reminder that
# falls due while everything is down.
#
# Usage: e2e/run.sh <image>     (run from adapters/dsh-onebot; needs onebot-stub installed on the host)
set -euo pipefail

IMAGE=${1:?image}
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
WORK=${WORK:-$(mktemp -d)}
DATA="$WORK/data"
export DSH_ONEBOT_TOKEN=e2e-token
mkdir -p "$DATA" "$WORK/out1" "$WORK/out2" "$WORK/out3" "$WORK/out4" "$WORK/out5" "$WORK/out6"
chmod 0777 "$DATA"   # the container runs as uid 10001

python "$HERE/fake_llm.py" --port 4000 --log "$WORK/llm.jsonl" >"$WORK/fake-llm.log" 2>&1 &
LLM_PID=$!
trap 'kill $LLM_PID 2>/dev/null || true; docker rm -f dsh-onebot >/dev/null 2>&1 || true' EXIT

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

for f in "$WORK"/bridge-*.log "$WORK"/fake-llm.log; do echo "=== $f"; tail -n 200 "$f"; done
exit $status
