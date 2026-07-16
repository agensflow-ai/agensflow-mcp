"""Benchmark entry point.

  python -m bench --base http://localhost:8000 --n 200 --seed 42

By default runs against a localhost instance with N=200 tasks. Each
run produces bench/results/seed-<seed>/{trace.csv, summary.json,
convergence.png} so two runs with the same seed are bit-identical.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

from bench.report import fetch_policy_snapshot, maybe_plot, write_csv, write_summary
from bench.runner import run_benchmark
from bench.scenarios import task_stream


def _issue_anon_key(base: str) -> str:
    req = urllib.request.Request(
        base.rstrip("/") + "/auth/anonymous",
        method="POST",
        data=b"{}",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["api_key"]


def main() -> int:
    parser = argparse.ArgumentParser(prog="bench")
    parser.add_argument("--base", default="http://localhost:8000",
                        help="AgensFlow base URL")
    parser.add_argument("--n", type=int, default=200,
                        help="number of synthetic tasks")
    parser.add_argument("--seed", type=int, default=42,
                        help="task-stream + draw seed (reproducible)")
    parser.add_argument("--key", default=None,
                        help="AgensFlow API key (will mint anon if omitted)")
    parser.add_argument("--out-dir", default=None,
                        help="output dir (default: bench/results/seed-<seed>)")
    args = parser.parse_args()

    # Tracked-by-default: the convergence chart + summary ARE the
    # benchmark deliverable, not scratch output. bench/results/ is a
    # visible directory in the repo and IS committed.
    out_dir = Path(args.out_dir or f"bench/results/seed-{args.seed}")
    out_dir.mkdir(parents=True, exist_ok=True)

    key = args.key or _issue_anon_key(args.base)

    print(f"  base:     {args.base}", flush=True)
    print(f"  N tasks:  {args.n}", flush=True)
    print(f"  seed:     {args.seed}", flush=True)
    print(f"  out dir:  {out_dir}", flush=True)
    print(f"  api key:  {key[:18]}…", flush=True)
    print(flush=True)
    print("=== driving tasks (every /route + /record is 2 hops) ===", flush=True)

    tasks = list(task_stream(args.n, args.seed))
    trace = run_benchmark(args.base, key, tasks, seed=args.seed)
    print(flush=True)

    write_csv(trace, out_dir / "trace.csv")
    policy = fetch_policy_snapshot(args.base, key)
    summary = write_summary(trace, policy, out_dir / "summary.json")
    plotted = maybe_plot(trace, out_dir / "convergence.png")

    print("=== regime convergence ===")
    for regime, agg in summary["regimes"].items():
        print(
            f"  {regime:<10s}  N={agg['n_tasks']:>3d}  "
            f"optimal_all={agg['optimal_pick_rate_overall']:.2%}  "
            f"optimal_last20={agg['optimal_pick_rate_last20']:.2%}  "
            f"regret={agg['cumulative_regret_final']:+.2f}  "
            f"(true-best={agg['true_optimal_action']})"
        )
    print()
    print(f"  ✓ wrote {out_dir / 'trace.csv'}")
    print(f"  ✓ wrote {out_dir / 'summary.json'}")
    if plotted:
        print(f"  ✓ wrote {out_dir / 'convergence.png'}")
    else:
        print("  (skipped plot — install matplotlib to get convergence.png)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
