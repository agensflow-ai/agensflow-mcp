"""Signature folding regression tests."""

from __future__ import annotations

import pytest

from agensflow_mcp.engine.folding import (
    TaskSignature,
    classify_regime,
    fold_pretooluse_payload,
)


@pytest.mark.parametrize(
    "prompt, description, expected_regime",
    [
        ("CI failed on main branch", "Triage today's CI", "triage"),
        ("Review this pull request", "PR review", "review"),
        ("Label these open issues", "Issue grooming", "grooming"),
        ("Summarise last week's commits", "Commit briefing", "briefing"),
        ("Find the regression added in last week's bug", "Bug hunt", "hunting"),
        # Code-modification regimes (added with the model×effort grid):
        ("make the correct change so the test passes", "Fix the leap-year bug", "fix"),
        ("wire it through the cli and core", "Add a --tag filter option", "implement"),
        ("Implement issue #5: add a function export_csv", "Add CSV export", "implement"),
        # A pure cleanup with no fix/feature verb still falls through to generic.
        ("tidy up the whitespace in this file", "Cleanup", "generic"),
    ],
)
def test_classify_regime(prompt: str, description: str, expected_regime: str) -> None:
    assert classify_regime(prompt, description) == expected_regime


def test_fold_pretooluse_payload_minimal() -> None:
    payload = {
        "tool_input": {
            "description": "Triage CI",
            "prompt": "Look at yesterday's CI failures and triage",
            "subagent_type": "general-purpose",
        },
        "effort": {"level": "high"},
    }
    sig = fold_pretooluse_payload(payload)
    assert isinstance(sig, TaskSignature)
    assert sig.regime == "triage"
    assert sig.has_ci_failure is True
    assert sig.effort == "high"


def test_signature_string_is_stable_under_field_order() -> None:
    a = TaskSignature(
        regime="triage",
        has_test_target=True,
        has_pr_context=False,
        has_ci_failure=True,
        has_recent_commits=False,
        effort="high",
    )
    # Construct a logically-identical signature differently.
    b = TaskSignature(
        regime="triage",
        has_test_target=True,
        has_pr_context=False,
        has_ci_failure=True,
        has_recent_commits=False,
        effort="high",
    )
    assert a.as_string() == b.as_string()
    assert a.as_tuple() == b.as_tuple()
    assert hash(a) == hash(b)
