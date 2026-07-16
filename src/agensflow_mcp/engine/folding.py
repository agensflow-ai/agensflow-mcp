"""Signature folding for coding-agent loops.

Day 1 scope: minimal viable folder that produces stable signatures from
Claude Code's PreToolUse payload. Five features inspired by Addy's
loop-engineering canonical workloads, mapped to AgensFlow's signature shape.

The signature is a tuple of:
  (regime_label, has_test_target, has_pr_context, has_ci_failure,
   has_recent_commits, effort_level, stage)
`stage` is empty for live PreToolUse traffic and set (BUILD/TEST/REVIEW)
only by the routed-pipeline experiment, so per-stage routing gets a
distinct signature WITHOUT changing any existing live signature string.

Where:
  regime_label  ∈ {triage, review, grooming, briefing, hunting, generic}
  effort_level  ∈ {low, medium, high}

Heuristics here are deliberately simple for Day 1 — Week 2-3 widens the
signature space once we have real traffic.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


# Regex hints that classify the prompt into a regime.
#
# Code-MODIFICATION regimes (fix / implement) are checked BEFORE the
# analysis regimes. A "fix the failing test" task is fundamentally a
# different workload from "triage the failing tests" — it edits code,
# runs tests, and a strong model often earns its cost there — yet both
# mention "failing", so without higher-priority modification hints the
# fix task would fold into `triage` and share a signature with analysis
# work. Distinct signatures let the substrate learn a separate policy
# for code-modification vs analysis.
_FIX_HINTS = re.compile(
    r"\b(fix|fixes|fixed|fixing|repair|repairs|patch|patches|debug|"
    r"resolve|resolves|refactor|refactors)\b",
    re.IGNORECASE,
)
# `\bimplement\b` (trailing boundary) so "not-yet-implemented" does NOT
# match. The add/build/create/write branch requires a feature-ish noun
# nearby so it doesn't fire on "write a summary".
_IMPLEMENT_HINTS = re.compile(
    r"\bimplement\b"
    r"|\b(add|build|create|write)\b[^.\n]{0,30}"
    r"\b(feature|option|command|filter|export|function|module|class|"
    r"endpoint|field|flag|method|parameter|argument)\b",
    re.IGNORECASE,
)

_TRIAGE_HINTS = re.compile(r"\b(triage|ci\b|failure|broken|fail(ed|ing)?)\b", re.IGNORECASE)
_REVIEW_HINTS = re.compile(r"\b(review|pr\b|pull request|redline|critique)\b", re.IGNORECASE)
_GROOMING_HINTS = re.compile(
    r"\b(issues?|backlog|label|prioriti(z|s)e|dupe|duplicates?|dedup\w*|groom\w*)\b",
    re.IGNORECASE,
)
_BRIEFING_HINTS = re.compile(r"\b(brief|summari[sz]e|commit|changelog|stand[- ]?up)\b", re.IGNORECASE)
_HUNTING_HINTS = re.compile(r"\b(bug|regression|hunt|search|find|broken since)\b", re.IGNORECASE)
_TEST_HINTS = re.compile(r"\btest|spec|pytest|jest|unittest\b", re.IGNORECASE)
_PR_HINTS = re.compile(r"\bpr\b|pull request|merge|branch", re.IGNORECASE)
_CI_HINTS = re.compile(r"\bci\b|workflow|github action|build", re.IGNORECASE)
_COMMIT_HINTS = re.compile(r"\bcommit|git log|push|main branch", re.IGNORECASE)


@dataclass(frozen=True)
class TaskSignature:
    """Folded representation of an incoming task. Hashable."""

    regime: str
    has_test_target: bool
    has_pr_context: bool
    has_ci_failure: bool
    has_recent_commits: bool
    effort: str
    stage: str = ""  # pipeline stage (BUILD/TEST/REVIEW); "" for live traffic

    def as_tuple(self) -> tuple[str, bool, bool, bool, bool, str, str]:
        return (
            self.regime,
            self.has_test_target,
            self.has_pr_context,
            self.has_ci_failure,
            self.has_recent_commits,
            self.effort,
            self.stage,
        )

    def as_string(self) -> str:
        """Stable string encoding for DB equality lookup.

        The `stage` key is emitted ONLY when set, so live (stage-less)
        traffic keeps its existing signature string bit-for-bit — no
        policy reset. The routed-pipeline experiment sets it to get a
        distinct per-stage signature.
        """
        payload = {
            "r": self.regime,
            "t": int(self.has_test_target),
            "p": int(self.has_pr_context),
            "c": int(self.has_ci_failure),
            "g": int(self.has_recent_commits),
            "e": self.effort,
        }
        if self.stage:
            payload["s"] = self.stage
        return json.dumps(payload, sort_keys=True)


def _match_regime(text: str) -> str | None:
    """First-match-wins over the priority-ordered hints. Modification
    regimes (fix > implement) precede the analysis regimes."""
    if _FIX_HINTS.search(text):
        return "fix"
    if _IMPLEMENT_HINTS.search(text):
        return "implement"
    if _TRIAGE_HINTS.search(text):
        return "triage"
    if _REVIEW_HINTS.search(text):
        return "review"
    if _GROOMING_HINTS.search(text):
        return "grooming"
    if _BRIEFING_HINTS.search(text):
        return "briefing"
    if _HUNTING_HINTS.search(text):
        return "hunting"
    return None


def classify_regime(prompt: str, description: str) -> str:
    """Pick a regime label from the task's description + prompt.

    The DESCRIPTION is the concise imperative intent ("Fix ...", "Review
    PR ...", "Add ... filter", "Triage ...") and is classified first, so
    a review task whose prompt mentions "fix issue #1" still folds to
    `review` rather than `fix`. Falls back to the description+prompt blob,
    then `generic`.
    """
    return (
        _match_regime(description)
        or _match_regime(f"{description}\n{prompt}")
        or "generic"
    )


def fold_pretooluse_payload(payload: dict[str, Any]) -> TaskSignature:
    """Fold a Claude Code PreToolUse hook payload into a TaskSignature.

    Expects the verified payload shape from WEEK_0_CLOSEOUT.md:
      {tool_input: {description, prompt, subagent_type}, effort: {level}, ...}
    """
    tool_input = payload.get("tool_input", {}) or {}
    description = tool_input.get("description", "") or ""
    prompt = tool_input.get("prompt", "") or ""

    effort_obj = payload.get("effort", {}) or {}
    effort = effort_obj.get("level", "medium") or "medium"

    # Optional explicit pipeline stage. Absent for live PreToolUse traffic;
    # the routed-pipeline experiment sets it (top-level or in tool_input)
    # so each stage gets its own signature without regex roulette.
    stage = payload.get("stage") or tool_input.get("stage") or ""

    blob = f"{description}\n{prompt}"

    return TaskSignature(
        regime=classify_regime(prompt, description),
        has_test_target=bool(_TEST_HINTS.search(blob)),
        has_pr_context=bool(_PR_HINTS.search(blob)),
        has_ci_failure=bool(_CI_HINTS.search(blob)),
        has_recent_commits=bool(_COMMIT_HINTS.search(blob)),
        effort=effort,
        stage=stage,
    )
