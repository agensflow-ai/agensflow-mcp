# Hook Integration Tests

End-to-end verification that the Claude Code hook path actually reaches
AgensFlow when sub-agents are dispatched. This is the **L2** layer
from [bench/README.md](../README.md) — integration wiring, separate
from L1 (substrate convergence) and L3 (policy effectiveness).

Two tests, both committed:

## 1. Simulated hook test (deterministic, no Claude CLI required)

```bash
python -m bench.integration.test_hook_simulated \
  --base https://<your-instance>.ondigitalocean.app
```

Pipes synthetic PreToolUse + SubagentStop JSON payloads directly through
the production hook scripts (`agf-route.sh`, `agf-record.sh`) — the
same shell scripts that ship via `agensflow-mcp init`. Verifies:

- `agf-route.sh` parses stdin correctly
- It POSTs to `/route` with the right shape
- The response is captured into `.agensflow/decisions/<session>.json`
- `agf-record.sh` reads the decision, computes token aggregates from a
  synthetic transcript, POSTs to `/record`
- `/policy/me` reflects the new event

This is the always-passes test. If this fails, the hook path is
broken regardless of how Claude Code is configured.

## 2. Real Claude Code test (manual end-to-end)

```bash
./bench/integration/test_hook_with_claude.sh \
  https://<your-instance>.ondigitalocean.app
```

Requires the `claude` CLI installed. Spawns Claude Code in headless
mode (`--print`) against [sandbox/](sandbox/) — a tiny synthetic
project with no real content — with an explicit prompt forcing the
Task tool, then verifies a new event landed at the hosted MCP. Costs
a few cents (one Haiku-level call) and a few seconds.

This is the test that proves the integration actually works when
Claude Code is involved, not just when we simulate it.

## What the sandbox is (and isn't)

`sandbox/` contains a handful of obviously-synthetic Python files
(`app.py`, `utils.py`, a fake test) plus a README. They're committed
to the repo so any reader can see exactly what gets sent through the
substrate during integration testing — no client work, no research
notes, no private data. The whole point is reproducibility.
