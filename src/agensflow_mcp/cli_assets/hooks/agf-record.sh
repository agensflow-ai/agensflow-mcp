#!/bin/bash
# AgensFlow Claude Code SubagentStop hook — free-tier.
#
# Reads SubagentStop event JSON on stdin. Extracts:
#   - session_id, agent_id, agent_type, agent_transcript_path
# Then aggregates per-turn token usage from agent_transcript_path and
# POSTs to AgensFlow's /record endpoint.
#
# Enterprise-tier deployments ship a companion hook that additionally computes
# behavioral observability metrics from the transcript.
#
# Env:
#   AGF_BASE  — AgensFlow MCP base URL
#   AGF_KEY   — AgensFlow API key
#
# Best-effort: never blocks the user's session. Errors logged but exit 0.

set -o pipefail

INPUT=$(cat)
AGF_BASE="${AGF_BASE:-http://localhost:8000}"
AGF_KEY_HEADER=""
[ -n "$AGF_KEY" ] && AGF_KEY_HEADER="Authorization: Bearer $AGF_KEY"

SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // ""')
AGENT_ID=$(echo "$INPUT" | jq -r '.agent_id // ""')
AGENT_TYPE=$(echo "$INPUT" | jq -r '.agent_type // ""')
TRANSCRIPT_PATH=$(echo "$INPUT" | jq -r '.agent_transcript_path // ""')
LAST_MSG=$(echo "$INPUT" | jq -r '.last_assistant_message // ""')

if [ -z "$SESSION_ID" ] || [ -z "$AGENT_ID" ]; then
    exit 0
fi

# Look up the matching routing decision from the .agensflow/decisions/ file.
DECISION_FILE="$CLAUDE_PROJECT_DIR/.agensflow/decisions/$SESSION_ID.json"
if [ ! -f "$DECISION_FILE" ]; then
    # No decision file — this SubagentStop didn't go through our /route.
    exit 0
fi

SIGNATURE_STR=$(jq -r '.signature_str // ""' "$DECISION_FILE")
ACTION_STR=$(jq -r '.action_str // ""' "$DECISION_FILE")

# Aggregate token usage from the per-turn transcript.
USAGE=$(python3 -c "
import json, sys
input_total = output_total = cache_create = cache_read = 0
model_id = '_default'
try:
    with open('$TRANSCRIPT_PATH') as f:
        for line in f:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            msg = obj.get('message') or {}
            usage = msg.get('usage')
            if usage:
                input_total += usage.get('input_tokens', 0) or 0
                output_total += usage.get('output_tokens', 0) or 0
                cache_create += usage.get('cache_creation_input_tokens', 0) or 0
                cache_read += usage.get('cache_read_input_tokens', 0) or 0
            m = msg.get('model')
            if m:
                model_id = m
except FileNotFoundError:
    pass

print(json.dumps({
  'input': input_total,
  'output': output_total,
  'cache_creation': cache_create,
  'cache_read': cache_read,
  'model_id': model_id,
}))
" 2>/dev/null)

if [ -z "$USAGE" ]; then
    USAGE='{"input":0,"output":0,"cache_creation":0,"cache_read":0,"model_id":"_default"}'
fi

TOKENS_INPUT=$(echo "$USAGE" | jq -r '.input')
TOKENS_OUTPUT=$(echo "$USAGE" | jq -r '.output')
TOKENS_CACHE_CREATION=$(echo "$USAGE" | jq -r '.cache_creation')
TOKENS_CACHE_READ=$(echo "$USAGE" | jq -r '.cache_read')
MODEL_ID=$(echo "$USAGE" | jq -r '.model_id')

# Build the /record request body — free-tier fields only.
BODY=$(jq -n \
    --arg sig "$SIGNATURE_STR" \
    --arg act "$ACTION_STR" \
    --arg sid "$SESSION_ID" \
    --arg aid "$AGENT_ID" \
    --arg atype "$AGENT_TYPE" \
    --arg model "$MODEL_ID" \
    --argjson tin "$TOKENS_INPUT" \
    --argjson tout "$TOKENS_OUTPUT" \
    --argjson tcc "$TOKENS_CACHE_CREATION" \
    --argjson tcr "$TOKENS_CACHE_READ" \
    '{
        signature_str: $sig,
        action_str: $act,
        session_id: $sid,
        agent_id: $aid,
        agent_type: $atype,
        tokens: {input: $tin, output: $tout, cache_creation: $tcc, cache_read: $tcr},
        model_id: $model,
        success: true,
        retries: 0
    }')

curl -sS --max-time 10 -X POST "$AGF_BASE/record" \
    -H "Content-Type: application/json" \
    ${AGF_KEY_HEADER:+-H "$AGF_KEY_HEADER"} \
    -d "$BODY" > /dev/null 2>&1

# Clean up the decision file.
rm -f "$DECISION_FILE" 2>/dev/null

exit 0
