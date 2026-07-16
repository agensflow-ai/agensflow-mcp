"""Compute convergence metrics + plot from a benchmark trace.

Three things we measure, all reproducible:

  1. Per-regime cumulative regret — how much true-reward we left on the
     table by not always picking the optimal variant. Tightening curve =
     UCB is exploiting; flat = it learned.

  2. Per-regime % optimal — fraction of recent calls where UCB picked
     the true-best variant. Rolling window so we see convergence.

  3. Final policy-graph state — pulled from /policy/me at the end of
     the run, so we can see what UCB believes the reward means are vs
     ground truth.

Outputs (under bench/results/seed-<seed>/):
  trace.csv          — full per-step trace
  summary.json       — per-regime aggregates + final policy snapshot
  convergence.png    — % optimal over time, one line per regime
                       (skipped silently if matplotlib not installed)
"""

from __future__ import annotations

import csv
import json
import urllib.request
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

from bench.runner import TraceRow
from bench.scenarios import TRUE_QUALITY, optimal_action


def _get(base: str, path: str, key: str) -> dict:
    req = urllib.request.Request(
        base.rstrip("/") + path,
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _rolling_optimal(trace: list[TraceRow], regime: str, window: int = 20) -> list[float]:
    """Sliding window: fraction of last-N picks for this regime that were optimal."""
    out: list[float] = []
    hits: list[int] = []
    for row in trace:
        if row.folded_regime != regime:
            continue
        hits.append(1 if row.chosen_was_optimal else 0)
        recent = hits[-window:]
        out.append(sum(recent) / len(recent))
    return out


def _cumulative_regret(trace: list[TraceRow], regime: str) -> list[float]:
    """Per-step cumulative regret = sum(optimal_mean - chosen_quality_mean)."""
    out: list[float] = []
    cum = 0.0
    for row in trace:
        if row.folded_regime != regime:
            continue
        chosen_mean = TRUE_QUALITY[regime].get(row.chosen_action, (0.5, 0))[0]
        cum += row.optimal_quality_mean - chosen_mean
        out.append(cum)
    return out


def write_csv(trace: list[TraceRow], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not trace:
        return
    fieldnames = list(asdict(trace[0]).keys())
    with out_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for row in trace:
            w.writerow(asdict(row))


def write_summary(
    trace: list[TraceRow], policy_snapshot: dict, out_path: Path
) -> dict:
    """Per-regime aggregates + final policy snapshot."""
    regimes_seen = sorted({r.folded_regime for r in trace})
    by_regime: dict[str, dict] = {}
    for regime in regimes_seen:
        rows = [r for r in trace if r.folded_regime == regime]
        n = len(rows)
        if n == 0:
            continue
        n_optimal = sum(1 for r in rows if r.chosen_was_optimal)
        last20 = rows[-20:]
        last20_optimal = sum(1 for r in last20 if r.chosen_was_optimal) / max(1, len(last20))
        cum_regret = _cumulative_regret(trace, regime)
        by_regime[regime] = {
            "n_tasks": n,
            "optimal_pick_rate_overall": n_optimal / n,
            "optimal_pick_rate_last20": last20_optimal,
            "cumulative_regret_final": cum_regret[-1] if cum_regret else 0.0,
            "true_optimal_action": optimal_action(regime),
        }

    summary = {
        "n_total": len(trace),
        "regimes": by_regime,
        "policy_snapshot": policy_snapshot,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2))
    return summary


def maybe_plot(trace: list[TraceRow], out_path: Path) -> bool:
    """Two stacked panels per regime:
       (top) rolling-window optimal-pick rate
       (bottom) cumulative regret — the honest UCB1 convergence signal,
                expected to grow sub-linearly (log).

    Returns True if plotted.
    """
    try:
        import matplotlib  # noqa: F401
        import matplotlib.pyplot as plt
    except ImportError:
        return False

    regimes_seen = sorted({r.folded_regime for r in trace})
    fig, axes = plt.subplots(2, 1, figsize=(10, 8), sharex=False)

    ax_top, ax_bot = axes

    for regime in regimes_seen:
        opt_series = _rolling_optimal(trace, regime, window=20)
        reg_series = _cumulative_regret(trace, regime)
        if not opt_series:
            continue
        ax_top.plot(range(len(opt_series)), opt_series, label=regime, linewidth=2)
        ax_bot.plot(range(len(reg_series)), reg_series, label=regime, linewidth=2)

    ax_top.set_xlabel("Tasks seen (per regime)")
    ax_top.set_ylabel("Fraction optimal (rolling 20)")
    ax_top.set_title("UCB convergence — rolling optimal pick rate")
    ax_top.set_ylim(0, 1.05)
    ax_top.axhline(1.0, color="gray", linestyle=":", alpha=0.5)
    ax_top.legend(loc="lower right")
    ax_top.grid(True, alpha=0.3)

    ax_bot.set_xlabel("Tasks seen (per regime)")
    ax_bot.set_ylabel("Cumulative regret")
    ax_bot.set_title(
        "Cumulative regret per regime — bounded by UCB1's O(log N) guarantee\n"
        "(log curvature visible only at much larger N; "
        "near-linear at N≈200 reflects steady-state exploration tail)"
    )
    ax_bot.legend(loc="upper left")
    ax_bot.grid(True, alpha=0.3)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=120)
    plt.close(fig)
    return True


def fetch_policy_snapshot(base: str, key: str) -> dict:
    """Pull /policy/me — what UCB believes the world looks like."""
    return _get(base, "/policy/me", key)
