"""End-to-end BYOK smoke — proves OpenRouter is actually hit.

Usage:
  export OPENROUTER_KEY="sk-or-v1-..."
  python scripts/smoke_byok.py [--base http://127.0.0.1:8765] [--model anthropic/claude-haiku-4.5]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def _post(url: str, body: dict, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8")
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _get(url: str, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read())


def _delete(url: str, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {}, method="DELETE")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("AGF_BASE", "http://127.0.0.1:8765"))
    parser.add_argument("--model", default=os.environ.get("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5"))
    args = parser.parse_args()

    or_key = os.environ.get("OPENROUTER_KEY", "")
    if not or_key.startswith("sk-or-"):
        print("error: set OPENROUTER_KEY to a real sk-or-... key", file=sys.stderr)
        return 1

    base = args.base.rstrip("/")

    print(f"==> base: {base}")
    print(f"==> judge model: {args.model}")

    # 1. health
    code, body = _get(f"{base}/health")
    print(f"[1] /health  → {code}  {body}")

    # 2. anon key
    code, body = _post(f"{base}/auth/anonymous", {})
    assert code == 200, body
    agf_key = body["api_key"]
    print(f"[2] /auth/anonymous → user={body['user_id']} tier={body['tier']} key={agf_key[:18]}…")

    auth = {"Authorization": f"Bearer {agf_key}"}

    # 3. register BYOK
    code, body = _post(
        f"{base}/auth/byok",
        {"openrouter_key": or_key, "model": args.model},
        headers=auth,
    )
    assert code == 200, body
    print(f"[3] /auth/byok register → {body}")

    code, body = _get(f"{base}/auth/byok", headers=auth)
    print(f"[3b] /auth/byok status → {body}")
    assert body["registered"], "BYOK should be registered after POST"

    # 4. /route — pick an action for a triage signature
    route_payload = {
        "session_id": "smoke-byok",
        "tool_name": "Agent",
        "tool_input": {
            "description": "Triage CI failures from yesterday",
            "prompt": "List failing CI jobs and group them by suspected cause",
            "subagent_type": "general-purpose",
        },
        "effort": {"level": "high"},
        "tool_use_id": "toolu_smoke_byok",
    }
    code, route_resp = _post(f"{base}/route", route_payload, headers=auth)
    assert code == 200, route_resp
    sig = route_resp["_agensflow"]["signature_str"]
    act = route_resp["_agensflow"]["action_str"]
    print(f"[4] /route → chose action={act}  sig={sig[:60]}…")

    # 5. /record with task_description + sub_agent_output → BYOK path fires
    record_payload = {
        "signature_str": sig,
        "action_str": act,
        "session_id": "smoke-byok",
        "agent_id": "agent-smoke-1",
        "agent_type": act.replace("subagent=", ""),
        "tokens": {"input": 1200, "output": 400, "cache_creation": 0, "cache_read": 0},
        "model_id": "claude-haiku-4-5",
        "success": True,
        "retries": 0,
        # These two fields are required for BYOK to fire:
        "task_description": "Look at yesterday's CI failures and triage them.",
        "sub_agent_output": (
            "Found 3 failing jobs: (1) flaky-test-suite — TimeoutError in "
            "tests/integration/test_search.py, retry suggestion: bump timeout. "
            "(2) lint-typescript — 2 unused imports in src/auth/oauth.ts. "
            "(3) build-docker — manifest digest mismatch on base image, suggest pinning."
        ),
        "byok_judge_model": args.model,
    }
    code, rec_resp = _post(f"{base}/record", record_payload, headers=auth)
    print(f"[5] /record → {code}")
    print(json.dumps(rec_resp, indent=2))

    qsrc = rec_resp.get("quality_source")
    if qsrc == "byok":
        print("\n  ✓ BYOK FIRED — check https://openrouter.ai/activity for the call.")
    elif qsrc == "success_proxy":
        print("\n  ✗ BYOK did NOT fire — fell through to success_proxy.")
        print("    Likely causes: invalid OpenRouter key, model name rejected, network error.")
        print("    Check server logs for byok_judge.http_error / byok_judge.timeout / byok_judge.error.")
    else:
        print(f"\n  ? quality_source = {qsrc}")

    # 6. /policy/me
    code, pol = _get(f"{base}/policy/me", headers=auth)
    print(f"\n[6] /policy/me → tier={pol['tier']}")
    for s in pol.get("signatures", []):
        print(f"    sig {s['regime']}  visits={s['total_visits']}")
        for a in s["actions"]:
            print(
                f"      • {a['action_str']:<40s} visits={a['visits']:>3d} "
                f"reward={a['reward_mean']:+.4f} fails={a['failure_count']}"
            )

    # 7. clean BYOK
    code, body = _delete(f"{base}/auth/byok", headers=auth)
    print(f"\n[7] /auth/byok remove → {body}")

    return 0 if qsrc == "byok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
