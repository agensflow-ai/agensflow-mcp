"""Synthetic task templates + ground-truth quality distributions.

For each regime we hold a private dict mapping variant.action_str →
(true_mean_quality, noise_sigma). The substrate doesn't see this; UCB
has to discover the winners through repeated draws.

The TRUE_QUALITY numbers are deliberate placeholders for the benchmark:
they're plausible but not load-bearing. The benchmark proves UCB
converges to *whatever* distribution we set, which is the load-bearing
substrate claim. Once we have real dogfood data (Week 2+ on a public
demo workload), the same scenarios get re-runnable with calibrated
numbers and the same convergence test still works.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Task:
    """A synthetic PreToolUse payload + the regime label it's meant to fold to."""

    regime: str  # the regime our folding *should* classify it as
    payload: dict


# Hidden ground truth — (true_mean_quality, noise_sigma) per (regime, action_str).
TRUE_QUALITY: dict[str, dict[str, tuple[float, float]]] = {
    "triage": {
        "subagent=Explore": (0.85, 0.08),         # Explore wins triage
        "subagent=general-purpose": (0.55, 0.10),
    },
    "review": {
        "subagent=general-purpose": (0.80, 0.08), # GP wins review
        "subagent=Explore": (0.45, 0.10),
    },
    "grooming": {
        "subagent=general-purpose": (0.75, 0.08), # GP wins grooming
        "subagent=Explore": (0.50, 0.10),
    },
    "briefing": {
        "subagent=general-purpose": (0.80, 0.08), # GP wins briefing
        "subagent=Explore": (0.45, 0.10),
    },
    "hunting": {
        "subagent=Explore": (0.85, 0.08),         # Explore wins hunting
        "subagent=general-purpose": (0.60, 0.10),
    },
    "generic": {
        "subagent=general-purpose": (0.65, 0.10), # roughly tied
        "subagent=Explore": (0.65, 0.10),
    },
}


def optimal_action(regime: str) -> str:
    """Return the action_str with the highest true mean for a regime."""
    return max(TRUE_QUALITY[regime].items(), key=lambda kv: kv[1][0])[0]


def draw_quality(regime: str, action_str: str, rng: random.Random) -> float:
    """Simulate one sub-agent outcome — clamp to [0, 1]."""
    mean, sigma = TRUE_QUALITY[regime].get(action_str, (0.5, 0.15))
    return max(0.0, min(1.0, rng.gauss(mean, sigma)))


# ---- Synthetic task templates — text designed to fold to the right regime. ----
# Each entry: phrases that the folding regex will match. No real prompts.

_TEMPLATES: dict[str, list[tuple[str, str]]] = {
    "triage": [
        ("Triage CI failures", "Look at failing CI jobs and group by suspected cause"),
        ("CI failure triage", "Yesterday's builds failed, triage the broken ones"),
        ("Broken pipeline triage", "Fail/failure analysis of overnight CI runs"),
    ],
    "review": [
        ("PR review", "Review the pull request and critique the redline"),
        ("Pull request review", "Review the PR — focus on logic and style"),
        ("Code review", "Critique this PR — look for bugs in the redline"),
    ],
    "grooming": [
        ("Issue grooming", "Prioritize the backlog and label dupe issues"),
        ("Backlog grooming", "Label issues by priority, dedupe the dupes"),
        ("Label issues", "Prioritize backlog issues and dedupe the dupes"),
    ],
    "briefing": [
        ("Standup briefing", "Brief the team on the latest changelog"),
        ("Daily briefing", "Summarize this morning's work for the standup"),
        ("Sprint summary", "Summarize the sprint changelog for a brief"),
    ],
    "hunting": [
        ("Bug hunt", "Hunt the regression by searching the codebase"),
        ("Hunt bug", "Search for the regression bug"),
        ("Regression hunt", "Find when the regression started; hunt it down"),
    ],
}


def make_task(regime: str, rng: random.Random, session_idx: int) -> Task:
    """Build one synthetic task that will fold to the requested regime."""
    description, prompt = rng.choice(_TEMPLATES[regime])
    effort = rng.choice(["low", "medium", "high"])
    return Task(
        regime=regime,
        payload={
            "session_id": f"bench-{session_idx}",
            "tool_name": "Agent",
            "tool_input": {
                "description": description,
                "prompt": prompt,
                "subagent_type": "general-purpose",
            },
            "effort": {"level": effort},
            "tool_use_id": f"toolu_bench_{session_idx}",
        },
    )


def task_stream(n: int, seed: int, regime_mix: dict[str, float] | None = None):
    """Yield N synthetic tasks, sampled from a regime-mix distribution.

    Default mix is uniform across the 5 non-generic regimes.
    """
    rng = random.Random(seed)
    if regime_mix is None:
        regime_mix = {r: 1.0 / 5 for r in ("triage", "review", "grooming", "briefing", "hunting")}

    regimes = list(regime_mix.keys())
    weights = [regime_mix[r] for r in regimes]
    for i in range(n):
        regime = rng.choices(regimes, weights=weights, k=1)[0]
        yield make_task(regime, rng, session_idx=i)
