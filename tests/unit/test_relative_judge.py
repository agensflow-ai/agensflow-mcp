"""Relative-judge panel: tie-resolution, majority aggregation, and acceptance short-circuits.
Pure logic — no network."""

from __future__ import annotations

from agensflow_mcp.engine.relative_judge import _aggregate, _resolve_pair, relative_quality


def test_resolve_pair_requires_consistency_across_orders() -> None:
    assert _resolve_pair("A", "B") == "candidate"   # candidate won in both orders
    assert _resolve_pair("B", "A") == "baseline"
    assert _resolve_pair("A", "A") == "tie"          # position bias (won as A both times) -> tie
    assert _resolve_pair("TIE", "TIE") == "tie"
    assert _resolve_pair("A", None) == "tie"         # a missing/garbled answer -> tie


def test_aggregate_strict_majority_else_half() -> None:
    assert _aggregate(["candidate", "candidate", "baseline"]) == 1.0
    assert _aggregate(["baseline", "baseline", "candidate"]) == 0.0
    assert _aggregate(["candidate", "baseline", "tie"]) == 0.5     # split -> tie (never undefined)
    assert _aggregate(["tie", "tie", "tie"]) == 0.5
    assert _aggregate(["candidate", "candidate", "candidate"]) == 1.0


def test_relative_quality_acceptance_short_circuits() -> None:
    # candidate fails acceptance -> 0, no judge invoked
    assert relative_quality("task", "candidate diff", False, "baseline diff", True) == 0.0
    # candidate passes, baseline fails -> auto-win 1.0, no judge invoked
    assert relative_quality("task", "candidate diff", True, "baseline diff", False) == 1.0
    # both pass but no key configured -> graceful 1.0 fallback (success-proxy)
    assert relative_quality("task", "candidate diff", True, "baseline diff", True,
                            openrouter_key=None) == 1.0
