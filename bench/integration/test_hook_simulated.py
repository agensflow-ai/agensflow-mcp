"""Simulated hook integration test — no Claude CLI required.

Pipes synthetic PreToolUse + SubagentStop JSON through the real
shipped hook scripts (agf-route.sh, agf-record.sh). Verifies the
full hook → HTTP → DB → policy-graph path end-to-end against a
target AgensFlow base URL.

This is the test that always works. If this fails, the hook path
is broken regardless of Claude Code configuration.

Usage:
  python -m bench.integration.test_hook_simulated \\
      --base https://<your-instance>.ondigitalocean.app
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from importlib.resources import files
from pathlib import Path


def _get(base: str, path: str, key: str) -> dict:
    req = urllib.request.Request(
        base.rstrip("/") + path,
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _post(base: str, path: str, body: dict, key: str | None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, json.loads(r.read())


def _ship_hooks(target_dir: Path) -> tuple[Path, Path]:
    """Copy the production hook scripts (from cli_assets) into target_dir/.claude/hooks/."""
    hooks_src = files("agensflow_mcp").joinpath("cli_assets/hooks")
    hooks_dst = target_dir / ".claude" / "hooks"
    hooks_dst.mkdir(parents=True, exist_ok=True)
    for name in ("agf-route.sh", "agf-record.sh"):
        src = hooks_src.joinpath(name)
        dst = hooks_dst / name
        dst.write_text(src.read_text())
        dst.chmod(0o755)
    return hooks_dst / "agf-route.sh", hooks_dst / "agf-record.sh"


def _build_pretooluse_payload(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "transcript_path": "/dev/null",
        "tool_name": "Agent",
        "tool_input": {
            "description": "Triage CI failures",
            "prompt": "Look at recent CI failures and group them by suspected cause",
            "subagent_type": "general-purpose",
        },
        "effort": {"level": "high"},
        "tool_use_id": f"toolu_sim_{session_id}",
    }


def _build_synthetic_transcript(transcript_path: Path, model_id: str) -> None:
    """Write a JSONL transcript with realistic per-turn usage data.

    Shape mirrors what the agf-record.sh hook expects: each line is a
    JSON object with `message: {usage: {input_tokens, output_tokens, ...},
    model, content: [{type: 'tool_use', name: ...}, ...]}`
    """
    turns = [
        {
            "message": {
                "model": model_id,
                "usage": {
                    "input_tokens": 1200, "output_tokens": 80,
                    "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                },
                "content": [
                    {"type": "tool_use", "name": "Read"},
                ],
            }
        },
        {
            "message": {
                "model": model_id,
                "usage": {
                    "input_tokens": 1320, "output_tokens": 150,
                    "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1200,
                },
                "content": [
                    {"type": "tool_use", "name": "Grep"},
                ],
            }
        },
        {
            "message": {
                "model": model_id,
                "usage": {
                    "input_tokens": 1500, "output_tokens": 320,
                    "cache_creation_input_tokens": 0, "cache_read_input_tokens": 2520,
                },
                "content": [],
            }
        },
    ]
    with transcript_path.open("w") as f:
        for t in turns:
            f.write(json.dumps(t) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(prog="bench.integration.test_hook_simulated")
    parser.add_argument("--base", required=True, help="AgensFlow base URL")
    parser.add_argument("--keep", action="store_true", help="don't delete the temp sandbox afterwards")
    args = parser.parse_args()

    base = args.base.rstrip("/")
    print(f"  base: {base}")

    # Mint a fresh anon AgensFlow key — independent from anything else
    # the user might already have. Keeps the test isolated.
    _, body = _post(base, "/auth/anonymous", {}, None)
    agf_key = body["api_key"]
    user_id = body["user_id"]
    print(f"  fresh anon key (user_id={user_id}): {agf_key[:18]}…")

    # Snapshot policy BEFORE so we can diff afterwards.
    before = _get(base, "/policy/me", agf_key)
    before_events = sum(s.get("total_visits", 0) for s in before.get("signatures", []))
    print(f"  policy snapshot (before): total_visits={before_events}")

    # Build a sandbox dir with hooks installed.
    tmp = Path(tempfile.mkdtemp(prefix="agensflow-integration-"))
    route_sh, record_sh = _ship_hooks(tmp)
    print(f"  sandbox: {tmp}")
    print(f"  ✓ wrote {route_sh}")
    print(f"  ✓ wrote {record_sh}")

    # Pretend Claude Code project dir == tmp (so $CLAUDE_PROJECT_DIR works).
    env = os.environ.copy()
    env["CLAUDE_PROJECT_DIR"] = str(tmp)
    env["AGF_BASE"] = base
    env["AGF_KEY"] = agf_key

    # 1. Fire PreToolUse hook.
    session_id = "sim-" + os.urandom(4).hex()
    pre_payload = _build_pretooluse_payload(session_id)
    print(f"\n[1] fire PreToolUse hook (session_id={session_id})")
    proc = subprocess.run(
        ["bash", str(route_sh)],
        input=json.dumps(pre_payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        print(f"    ✗ hook script returned {proc.returncode}")
        print(f"    stderr: {proc.stderr[:500]}")
        return 1
    # The hook STRIPS _agensflow from stdout (Claude Code only wants
    # hookSpecificOutput) and writes the envelope to the decision file.
    # So we verify stdout has hookSpecificOutput, then load the envelope
    # from disk.
    hook_output = json.loads(proc.stdout or "{}")
    hso = hook_output.get("hookSpecificOutput", {})
    if hso.get("permissionDecision") != "allow":
        print(f"    ✗ hookSpecificOutput missing or not 'allow'")
        print(f"    stdout: {proc.stdout[:500]}")
        return 2
    print(f"    ✓ hookSpecificOutput.permissionDecision={hso['permissionDecision']}")
    print(f"    ✓ reason: {hso.get('permissionDecisionReason', '')[:80]}")

    # The envelope lives in the decision file, not stdout.
    decision_file = tmp / ".agensflow" / "decisions" / f"{session_id}.json"
    if not decision_file.exists():
        print(f"    ✗ decision file missing: {decision_file}")
        return 3
    agf_envelope = json.loads(decision_file.read_text())
    if not agf_envelope.get("signature_str") or not agf_envelope.get("action_str"):
        print(f"    ✗ decision file missing signature_str/action_str")
        print(f"    contents: {decision_file.read_text()[:500]}")
        return 4
    print(f"    ✓ decision file: signature={agf_envelope['signature_str'][:50]}…")
    print(f"    ✓ decision file: action={agf_envelope['action_str']}")

    # 2. Write a synthetic transcript and fire SubagentStop.
    transcript_path = tmp / "transcript.jsonl"
    model_id = "claude-haiku-4-5-20251001"
    _build_synthetic_transcript(transcript_path, model_id)

    stop_payload = {
        "session_id": session_id,
        "transcript_path": str(transcript_path),
        "agent_id": "sim-agent-1",
        "agent_type": agf_envelope["action_str"].replace("subagent=", ""),
        "agent_transcript_path": str(transcript_path),
        "last_assistant_message": "Synthetic complete.",
    }
    print(f"\n[2] fire SubagentStop hook")
    proc = subprocess.run(
        ["bash", str(record_sh)],
        input=json.dumps(stop_payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        print(f"    ✗ hook script returned {proc.returncode}")
        print(f"    stderr: {proc.stderr[:500]}")
        return 4
    print("    ✓ record hook returned 0")

    # 3. Verify decision file cleaned up.
    if decision_file.exists():
        print(f"    ⚠ decision file NOT cleaned up: {decision_file}")
    else:
        print("    ✓ decision file cleaned up")

    # 4. Poll /policy/me to see the new event landed.
    after = _get(base, "/policy/me", agf_key)
    after_events = sum(s.get("total_visits", 0) for s in after.get("signatures", []))
    delta = after_events - before_events
    print(f"\n[3] policy snapshot (after): total_visits={after_events}  (delta=+{delta})")

    if delta < 1:
        print("    ✗ no new event reached the substrate")
        return 5

    # 5. Show the new signature so we know it matches.
    for sig in after["signatures"]:
        for action in sig["actions"]:
            print(
                f"    • {sig['regime']:<10s}  {action['action_str']:<32s}  "
                f"visits={action['visits']:>3d}  reward={action['reward_mean']:+.3f}"
            )

    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n  ✓ PASS — hook path is wired end-to-end")
    return 0


if __name__ == "__main__":
    sys.exit(main())
