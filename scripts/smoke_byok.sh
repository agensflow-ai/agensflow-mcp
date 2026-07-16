#!/bin/bash
# Smoke test for BYOK judge — fires a real OpenRouter call.
#
# Usage:
#   export OPENROUTER_KEY="sk-or-v1-..."
#   ./scripts/smoke_byok.sh
#
# Assumes the server is already running on http://127.0.0.1:8765
# (start with `agensflow-mcp serve --port 8765` in another shell).

set -euo pipefail

BASE="${AGF_BASE:-http://127.0.0.1:8765}"
KEY="${OPENROUTER_KEY:-}"
MODEL="${OPENROUTER_MODEL:-anthropic/claude-haiku-4.5}"

if [ -z "$KEY" ]; then
    echo "error: set OPENROUTER_KEY env var to a real sk-or-... key" >&2
    exit 1
fi
if [[ "$KEY" != sk-or-* ]]; then
    echo "error: OPENROUTER_KEY must start with sk-or-" >&2
    exit 1
fi

echo "=== 1. health"
curl -sS "$BASE/health" && echo

echo "=== 2. get a fresh anon AgensFlow key"
AGF_KEY=$(curl -sS -X POST "$BASE/auth/anonymous" | python3 -c "import sys,json;print(json.load(sys.stdin)['api_key'])")
echo "agensflow key: $AGF_KEY"

echo "=== 3. register the real OpenRouter key as BYOK judge"
curl -sS -X POST -H "Authorization: Bearer $AGF_KEY" -H "Content-Type: application/json" \
    -d "$(python3 -c "import json,os,sys; print(json.dumps({'openrouter_key': os.environ['OPENROUTER_KEY'], 'model': os.environ.get('OPENROUTER_MODEL', 'anthropic/claude-haiku-4.5')}))")" \
    "$BASE/auth/byok" && echo

echo "=== 4. route a /route call to seed a signature"
ROUTE_RESP=$(curl -sS -X POST -H "Authorization: Bearer $AGF_KEY" -H "Content-Type: application/json" \
    -d '{"session_id":"smoke-byok","tool_name":"Agent","tool_input":{"description":"Triage CI failures from yesterday","prompt":"List failing CI jobs and group them by suspected cause","subagent_type":"general-purpose"},"effort":{"level":"high"},"tool_use_id":"toolu_smoke_byok"}' \
    "$BASE/route")
echo "$ROUTE_RESP" | python3 -m json.tool

SIG=$(echo "$ROUTE_RESP" | python3 -c "import sys,json;print(json.load(sys.stdin)['_agensflow']['signature_str'])")
ACT=$(echo "$ROUTE_RESP" | python3 -c "import sys,json;print(json.load(sys.stdin)['_agensflow']['action_str'])")

echo "=== 5. POST /record with task_description + sub_agent_output → BYOK fires"
RECORD_BODY=$(python3 -c "
import json, sys
print(json.dumps({
  'signature_str': $(python3 -c "import json,sys;print(json.dumps('$SIG'))"),
  'action_str': '$ACT',
  'session_id': 'smoke-byok',
  'agent_id': 'agent-smoke-1',
  'agent_type': 'general-purpose',
  'tokens': {'input': 1200, 'output': 400, 'cache_creation': 0, 'cache_read': 0},
  'model_id': 'claude-haiku-4-5',
  'success': True,
  'retries': 0,
  'task_description': 'Look at yesterday CI failures and triage them.',
  'sub_agent_output': 'Found 3 failing jobs: (1) flaky-test-suite — TimeoutError in tests/integration/test_search.py, retry suggestion: bump timeout. (2) lint-typescript — 2 unused imports in src/auth/oauth.ts. (3) build-docker — manifest digest mismatch on base image, suggest pinning.',
  'byok_judge_model': '$MODEL'
}))
")
echo "$RECORD_BODY" | python3 -m json.tool
echo "---"
curl -sS -X POST -H "Authorization: Bearer $AGF_KEY" -H "Content-Type: application/json" \
    -d "$RECORD_BODY" \
    "$BASE/record" | python3 -m json.tool

echo "=== 6. /policy/me — confirm signature recorded with a non-trivial reward"
curl -sS -H "Authorization: Bearer $AGF_KEY" "$BASE/policy/me" | python3 -m json.tool

echo
echo "✓ done. If quality_source=='byok' in step 5, OpenRouter was hit."
echo "  Check usage at https://openrouter.ai/activity"
