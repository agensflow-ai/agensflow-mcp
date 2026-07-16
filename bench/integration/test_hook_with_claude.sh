#!/bin/bash
# Real Claude Code integration test for the AgensFlow hook path.
#
# Spawns `claude --print` against bench/integration/sandbox/ with an
# explicit prompt that forces the Task tool, then verifies a new
# event landed at the hosted MCP. Costs a few cents (one Haiku call)
# and ~30s.
#
# Usage:
#   ./bench/integration/test_hook_with_claude.sh https://<your-instance>.ondigitalocean.app
#
# Prerequisites:
#   - `claude` CLI installed (`which claude` works)
#   - `jq` installed
#   - AgensFlow instance reachable at the given URL

set -euo pipefail

BASE="${1:-}"
if [ -z "$BASE" ]; then
    echo "usage: $0 <base-url>" >&2
    exit 1
fi
BASE="${BASE%/}"

if ! command -v claude >/dev/null 2>&1; then
    echo "  ✗ claude CLI not installed (try: npm install -g @anthropic-ai/claude-code)" >&2
    exit 2
fi
if ! command -v jq >/dev/null 2>&1; then
    echo "  ✗ jq required (brew install jq)" >&2
    exit 2
fi

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SANDBOX_SRC="$REPO_ROOT/bench/integration/sandbox"
WORK=$(mktemp -d -t agensflow-claude-XXXXXX)
trap 'rm -rf "$WORK"' EXIT

echo "  base:    $BASE"
echo "  sandbox: $SANDBOX_SRC"
echo "  work:    $WORK"

# Copy the synthetic sandbox into a fresh work dir.
cp -R "$SANDBOX_SRC"/. "$WORK/"

cd "$WORK"

# Mint a fresh anon AgensFlow key and install hooks pointing at $BASE.
echo
echo "[1] install hooks"
agensflow-mcp init --base "$BASE" > .agensflow-init.log
AGF_KEY=$(jq -r .api_key "$HOME/.agensflow/credentials")
echo "    AGF_KEY: ${AGF_KEY:0:18}…"

# Snapshot policy before.
BEFORE=$(curl -sS -H "Authorization: Bearer $AGF_KEY" "$BASE/policy/me")
BEFORE_VISITS=$(echo "$BEFORE" | jq '[.signatures[].total_visits] | add // 0')
echo "    before: total_visits=$BEFORE_VISITS"

# Source the env that init wrote (sets AGF_BASE + AGF_KEY for the hooks).
# shellcheck disable=SC1091
source .claude/agensflow.env

# Spawn Claude Code with an explicit Task-forcing prompt.
echo
echo "[2] run claude --print (forces Task tool)"
PROMPT="Use the Task tool with subagent_type=general-purpose, description=Explore sandbox, and prompt=List the .py files in this directory. Just call the tool once, then return the file list."
set +e
claude --print --max-turns 3 "$PROMPT" > .claude-output.txt 2>&1
CLAUDE_EXIT=$?
set -e
echo "    claude exit=$CLAUDE_EXIT"
head -20 .claude-output.txt | sed 's/^/    | /'

# Give the SubagentStop hook a moment to finish posting.
sleep 2

# Snapshot policy after.
AFTER=$(curl -sS -H "Authorization: Bearer $AGF_KEY" "$BASE/policy/me")
AFTER_VISITS=$(echo "$AFTER" | jq '[.signatures[].total_visits] | add // 0')
DELTA=$((AFTER_VISITS - BEFORE_VISITS))
echo
echo "[3] after: total_visits=$AFTER_VISITS  (delta=+$DELTA)"

if [ "$DELTA" -lt 1 ]; then
    echo "    ✗ FAIL — no new event reached the substrate"
    echo "    likely cause: Claude didn't actually call the Task tool"
    echo "    full claude output:"
    cat .claude-output.txt | sed 's/^/    | /'
    exit 3
fi

echo "$AFTER" | jq -r '.signatures[] | "    • \(.regime)  visits=\(.total_visits)  actions=\([.actions[].action_str] | join(", "))"'

echo
echo "  ✓ PASS — Claude Code → hook → AgensFlow path works end-to-end"
