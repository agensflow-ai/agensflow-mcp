#!/bin/bash
# AgensFlow Claude Code PreToolUse hook — production.
#
# Reads the hook event JSON on stdin, POSTs it to AgensFlow's /route
# endpoint, writes the hookSpecificOutput back to stdout (which Claude
# Code reads as the routing decision).
#
# Configured via environment variables, typically set in settings.json
# or your shell environment:
#   AGF_BASE  — AgensFlow MCP base URL (e.g. http://localhost:8000)
#   AGF_KEY   — your AgensFlow API key (agf_...)
#
# Falls through gracefully on any error: returns a passthrough decision
# so Claude Code keeps working even if AgensFlow is down.

set -o pipefail

INPUT=$(cat)
AGF_BASE="${AGF_BASE:-http://localhost:8000}"
AGF_KEY_HEADER=""
[ -n "$AGF_KEY" ] && AGF_KEY_HEADER="Authorization: Bearer $AGF_KEY"

RESPONSE=$(curl -sS --max-time 5 -X POST "$AGF_BASE/route" \
    -H "Content-Type: application/json" \
    ${AGF_KEY_HEADER:+-H "$AGF_KEY_HEADER"} \
    -d "$INPUT" 2>/dev/null)

if [ -z "$RESPONSE" ]; then
    cat <<'JSON'
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "allow",
    "additionalContext": "[agensflow] unreachable; passthrough"
  }
}
JSON
    exit 0
fi

# Save the _agensflow envelope so the SubagentStop hook can echo it back.
ENVELOPE=$(echo "$RESPONSE" | jq -c '._agensflow // empty')
if [ -n "$ENVELOPE" ] && [ "$ENVELOPE" != "null" ]; then
    mkdir -p "$CLAUDE_PROJECT_DIR/.agensflow/decisions" 2>/dev/null
    SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // "unknown"')
    echo "$ENVELOPE" > "$CLAUDE_PROJECT_DIR/.agensflow/decisions/$SESSION_ID.json"
fi

# Echo the hookSpecificOutput portion to stdout (Claude Code reads it).
echo "$RESPONSE" | jq -c '{hookSpecificOutput}'

exit 0
