# Privacy & Data Handling

This document describes exactly what data flows through AgensFlow MCP,
what is stored, what is logged, and what leaves the server. It's
written to match the code, not the marketing — every claim below is
backed by a specific file and line reference you can verify yourself.

If you find a discrepancy between this document and the code, the code
is wrong: please open an issue.

## TL;DR

- **The substrate only sees structural metadata.** Regime label (one of
  six categories), three boolean feature flags, effort level. No prompt
  text, no file paths, no code, ever, in the substrate.
- **The optional judge mode forwards content to OpenRouter and only to
  OpenRouter.** You enable it by registering your own OpenRouter API
  key. Content never touches our database and never appears in our
  logs.
- **You can run with no content forwarding at all** by simply not
  registering a BYOK key. The substrate falls back to a binary
  success/failure signal and still learns.

## What the substrate sees (always)

Every `/route` and `/record` call sends these to AgensFlow:

| Field | Example | Why we need it |
|---|---|---|
| `signature_str` | `{"r":"triage","e":"high","t":0,"p":0,"c":1,"g":0}` | The folded categorical signature — keys are regime, effort, has_test_target, has_pr_context, has_ci_failure, has_recent_commits |
| `action_str` | `subagent=Explore` | Which sub-agent variant was picked |
| `session_id`, `agent_id` | opaque strings from Claude Code | Correlation only |
| `tokens.{input,output,cache_*}` | integers | Cost normalization for reward |
| `model_id` | `claude-haiku-4-5` | Cost normalization for reward |
| `success`, `retries` | bool, int | Fallback quality signal |

**What we never receive in `/route` or `/record`**: the raw `description`
or `prompt` text from your `tool_input` field. Folding happens on your
client (the hook script) before the substrate ever sees a request — see
[folding.py](src/agensflow_mcp/engine/folding.py) where the prompt and
description are reduced to six categorical bits with `regex.search()`,
then discarded.

## What the BYOK judge mode adds

If — and only if — you register an OpenRouter key via `/auth/byok`,
`/record` accepts two additional fields:

- `task_description` — your task description string
- `sub_agent_output` — the sub-agent's response

These are used **once**: to construct an HTTPS POST body to
`https://openrouter.ai/api/v1/chat/completions`. After the call returns
a numeric score, both fields are dropped. They are:

- ✗ Never written to the database (verified: `record_dispatch_outcome`
  at [policy_graph.py](src/agensflow_mcp/db/policy_graph.py) does not
  accept these arguments).
- ✗ Never written to a log file (verified: no `log.*` call in
  [outcomes.py](src/agensflow_mcp/http_routes/outcomes.py) or
  [byok_judge.py](src/agensflow_mcp/engine/byok_judge.py) takes them as
  kwargs).
- ✗ Never echoed in error responses. When OpenRouter returns an HTTP
  error, we log only the status code — not the response body —
  precisely because OpenRouter sometimes echoes the request payload
  back in error responses.
- ✓ Forwarded over TLS to OpenRouter only. OpenRouter's data handling
  is governed by their own terms; we recommend you read them at
  https://openrouter.ai/privacy.

## How to opt out of content forwarding

Just don't register a BYOK key. With no BYOK, every `/record` call
falls back to `quality_source: "success_proxy"` — your reward signal
becomes binary (1.0 if the sub-agent succeeded, 0.0 otherwise). The
substrate still learns; convergence is slower because the signal is
coarser.

To remove a previously-registered key:
```bash
curl -X DELETE -H "Authorization: Bearer $AGF_KEY" $AGF_BASE/auth/byok
```

The encrypted key blob is set to NULL in the database (verified:
[byok.py:124](src/agensflow_mcp/http_routes/byok.py)).

## What we store at rest

These are every column of every table. Database schema lives in
[models.py](src/agensflow_mcp/db/models.py).

### `users`
`id`, `api_key_lookup` (SHA-256), `api_key_hash` (argon2id),
`scope`, `byok_judge_key_hash` (Fernet-encrypted, argon2id-hashed,
nullable), `is_pro`, `is_enterprise`, `github_id` (nullable),
`email` (nullable), `oauth_provider` (nullable), `created_at`,
`last_seen_at`.

**No content.** API keys (yours and your OpenRouter BYOK key) are
hashed before storage; the BYOK key is additionally Fernet-encrypted
using a server-side secret so we can decrypt it on demand to make
judge calls but the database alone is not enough to recover it.

### `signatures`
`id`, `user_id`, `signature_str` (the JSON above), `regime` (the label
string), `total_visits` (int), timestamps.

**No content.** The signature_str contains only the six categorical
keys.

### `actions`
`id`, `signature_id`, `action_str` (e.g. `"subagent=Explore"`),
`visits`, `reward_mean`, `reward_m2` (Welford variance), `failure_count`,
timestamps.

**No content.** Bandit statistics only.

### `outcome_events`
`id`, `user_id`, `signature_id`, `action_id`, token counts (4 cols),
`cost_micro_usd`, `success`, `retries`, `quality_signal`, `reward`,
`session_id`, `agent_id`, `agent_type`, `ts`.

**No content.** All numerics, IDs, and identifiers. Enterprise-tier deployments
may add companion tables via a private overlay for additional observability; any
such tables store only scalar numerics, never task content.

### `audit_events`
`id`, `user_id`, `kind` (e.g. `"api_key.issued"`, `"byok.registered"`),
`actor_ip`, `details` (JSON, max 1024 chars), `ts`.

**Audited at every call site.** Every `record_audit()` call passes only
structural metadata — model name, IP, path label. No request bodies
ever enter the `details` field.

## What we log

Structured logs (`structlog`) at INFO and WARNING level. We log:

- Startup / shutdown events
- One line per `/route` call: `user_id`, `tier`, `signature_id`,
  `regime`, `effort`, `action_str`, `visits`, `reward_mean`,
  `rewrite_applied`, `original_subagent`. **No prompt or description.**
- One line per `/record` call: `user_id`, `signature_str`, `action_str`,
  `success`, `retries`, `cost_usd`, `reward`, `quality_source`,
  `event_id`. **No task content.**
- BYOK lifecycle: `user_id`, `model` name. **No keys, no content.**
- BYOK judge failures: status code, timeout, exception type. **No
  response body, no payload.**

## API key lifecycle

- Generated client-side with `secrets.token_urlsafe(32)` (≈192 bits
  entropy).
- Returned **once** in the `X-AgensFlow-Api-Key` response header.
- Stored as both a SHA-256 lookup hash (for fast indexed lookup) and an
  argon2id hash (for verification). The plaintext is gone after issuance.
- Re-issuance on a lost key requires a fresh `/auth/anonymous` call
  (creates a new user) or, once Stage 2 OAuth ships, a re-auth via your
  identity provider.

## Self-host

The entire MCP runs from one Docker image with one Postgres dependency.
If you don't trust our hosted instance, run your own — see
[DEPLOY.md](DEPLOY.md). The data plane is identical; the only thing the
hosted instance has that a self-host doesn't is the convenience of not
operating it yourself.

## Verifying this document

Every claim above has a code reference. If you find a discrepancy,
please file an issue — that's a bug we want to know about.
