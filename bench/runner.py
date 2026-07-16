"""Drive synthetic tasks through a target AgensFlow instance.

For each task:
  1. POST /route → server returns (signature_str, action_str)
  2. Locally draw a quality from ground-truth distribution for
     (intended regime, action_str)
  3. POST /record with verifier_signal=drawn_quality (no judge call,
     no real content)
  4. Append to a trace for the report stage.

The substrate sees only what every real client sees:
  - Folding-derived signature
  - A numeric verifier_signal in /record
It does NOT see the ground truth, nor that this is a benchmark.
"""

from __future__ import annotations

import json
import random
import urllib.request
from dataclasses import asdict, dataclass

from bench.scenarios import TRUE_QUALITY, Task, draw_quality, optimal_action


@dataclass
class TraceRow:
    """One step in the benchmark trace."""

    step: int
    intended_regime: str
    folded_regime: str
    chosen_action: str
    optimal_action: str
    chosen_was_optimal: bool
    quality: float
    optimal_quality_mean: float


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


def _folded_regime(signature_str: str) -> str:
    """Pull the regime label out of the signature JSON."""
    obj = json.loads(signature_str)
    return obj.get("r", "generic")


def run_one(base: str, key: str, task: Task, step: int, rng: random.Random) -> TraceRow:
    """One /route + /record cycle for one synthetic task."""
    code, route_resp = _post(base, "/route", task.payload, key)
    sig = route_resp["_agensflow"]["signature_str"]
    act = route_resp["_agensflow"]["action_str"]
    folded = _folded_regime(sig)

    # Draw quality from ground truth for the regime our folder ACTUALLY picked
    # (not the intended regime). If folding is wrong, the substrate is
    # learning the wrong thing — and the report will show it.
    quality = draw_quality(folded, act, rng)

    record_payload = {
        "signature_str": sig,
        "action_str": act,
        "session_id": task.payload["session_id"],
        "agent_id": f"bench-agent-{step}",
        "agent_type": act.replace("subagent=", ""),
        "tokens": {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0},
        "model_id": "claude-haiku-4-5",
        "success": quality > 0.5,
        "retries": 0,
        "verifier_signal": quality,
    }
    code, _ = _post(base, "/record", record_payload, key)

    opt = optimal_action(folded)
    return TraceRow(
        step=step,
        intended_regime=task.regime,
        folded_regime=folded,
        chosen_action=act,
        optimal_action=opt,
        chosen_was_optimal=(act == opt),
        quality=quality,
        optimal_quality_mean=TRUE_QUALITY[folded][opt][0],
    )


def run_benchmark(
    base: str,
    key: str,
    tasks,
    seed: int = 0,
    progress_every: int = 10,
) -> list[TraceRow]:
    """Run a full benchmark; return per-step trace.

    Prints one line per `progress_every` tasks so you can see it's
    alive — hosted runs against Frankfurt do ~2 HTTPS round-trips per
    task, so a 300-task run takes minutes.
    """
    import time

    rng = random.Random(seed * 1000003)  # independent from task-stream seed
    trace: list[TraceRow] = []
    total = len(tasks) if hasattr(tasks, "__len__") else None
    t0 = time.monotonic()

    for i, task in enumerate(tasks):
        row = run_one(base, key, task, step=i, rng=rng)
        trace.append(row)
        done = i + 1
        if progress_every and (done == 1 or done % progress_every == 0 or done == total):
            elapsed = time.monotonic() - t0
            rate = done / elapsed if elapsed > 0 else 0
            window = trace[-progress_every:]
            recent_opt = sum(1 for r in window if r.chosen_was_optimal) / len(window)
            if total:
                eta = (total - done) / rate if rate > 0 else 0
                print(
                    f"  [{done:>4d}/{total}]  "
                    f"{rate:.1f} req/s  "
                    f"recent_optimal={recent_opt:.0%}  "
                    f"eta={eta:.0f}s",
                    flush=True,
                )
            else:
                print(f"  [{done:>4d}]  {rate:.1f} req/s  recent_optimal={recent_opt:.0%}",
                      flush=True)
    return trace


def trace_to_dicts(trace: list[TraceRow]) -> list[dict]:
    return [asdict(r) for r in trace]
