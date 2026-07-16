"""Relative quality judge — free-tier 3-judge cross-family panel.

Free-tier deployments use this as the quality signal for `/record` (called from
Claude Code / codex clients) and can invoke it via `POST /judge/relative`.
Callers supply their own list of OpenRouter model ids; the module ships a
sensible default panel but does NOT hardcode the choice.

The graded quality signal for the reward (`verifier_signal`), continuous in [0,1]. Each judge in a
cross-family panel scores BOTH candidate and baseline on per-axis floats and a holistic score; we
average across judges AND across both presentation orders (kills position bias). The substrate sees a
real continuum, not 3 bins — so it can learn graded quality differences.

Acceptance short-circuits the judges — we never judge a passing diff against a failing one (Med-6):
    candidate FAILS              -> Q = 0.0   (gated; no judge call)
    candidate passes, base FAILS -> Q = 1.0   (passing beats failing; no judge call)
    BOTH pass                    -> panel verdict -> Q in [0, 1] continuous

Per-axis scoring follows the paper's RULER pattern (`agensflow.learning.ruler.core.DEFAULT_RUBRIC`)
adapted to code-diff comparison: correctness, completeness, precision, robustness — each in [0,1].
The composed scalar is the equal-weighted mean of the four axes; judge "score" (holistic) is recorded
as telemetry / sanity check on the composed value, not used in Q directly.

Reliability: a judge that returns malformed JSON / missing axes is DROPPED from the panel mean (recorded
in detail.verdicts with verdict='unavailable'). If all judges fail, Q falls back to the success-proxy
1.0 (tolerant — never breaks the loop on judge unreliability). No key -> 1.0 fallback the same way.

Loaded by file path in the experiment (no package install), so: stdlib-only at import; httpx/asyncio
are imported lazily inside the network paths.
"""

from __future__ import annotations

import json
import re
import statistics

# Sensible default cross-family panel (3 judges, odd-count for tiebreak). Callers
# override via the `models=` kwarg on `relative_quality*` or via HTTP payload on
# `POST /judge/relative`. These IDs happen to be what agensflow's own experiments
# use; nothing about this module is coupled to these particular models.
DEFAULT_JUDGE_MODELS = (
    "x-ai/grok-4.3",
    "openai/gpt-5.4-mini",
    "qwen/qwen3.6-flash",
)
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
JUDGE_TIMEOUT_S = 25.0
_DIFF_CAP = 12000  # chars per solution included in the prompt — raised from 6000 after v4 caught the
# pycache-pollution issue (judges saw mostly bytecode binary file headers before real .py code with
# the old 6000 cap). Now: pycache excluded at capture, AND cap doubled so multi-file coord diffs fit.

AXES = ("correctness", "completeness", "precision", "robustness")

RELATIVE_RUBRIC = (
    "You are comparing two candidate code-diff solutions (A and B) to the SAME software task. Score "
    "each solution INDEPENDENTLY on these axes, each in [0.0, 1.0]:\n"
    "  1. correctness  - does the diff actually do what the task asks?\n"
    "  2. completeness - are all acceptance criteria covered, including stated edge cases?\n"
    "  3. precision    - minimal-change, no dead code, no needless churn?\n"
    "  4. robustness   - handles edge cases / failure modes implied by the task?\n"
    "Use the comparison across A and B to ANCHOR the scale: the better solution should be near 1.0, "
    "the worse near 0.0; they can land close if quality is similar. Also produce a holistic 'score' in "
    "[0.0, 1.0] reflecting overall judgment, plus a one-sentence reason.\n"
    "REQUIRED — every solution MUST include all four axis_scores; do not omit any. Respond with ONLY "
    'this JSON object, no prose:\n'
    '{"A": {"axis_scores": {"correctness": <f>, "completeness": <f>, "precision": <f>, '
    '"robustness": <f>}, "score": <f>, "reason": "<one sentence>"},\n'
    ' "B": {"axis_scores": {"correctness": <f>, "completeness": <f>, "precision": <f>, '
    '"robustness": <f>}, "score": <f>, "reason": "<one sentence>"}}'
)


def _clamp01(x) -> float:
    """Clamp to [0,1]; non-numerics -> 0.0 (drops one bad axis without poisoning the average)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _composed(axis_scores: dict) -> float:
    """Equal-weighted mean of the four axes; matches e07's default `axis_weights={}` path."""
    return sum(_clamp01(axis_scores.get(a)) for a in AXES) / len(AXES)


def _parse_side(obj) -> dict | None:
    """Validate one side's payload: axis_scores must have ALL four AXES, each numeric; score + reason
    optional (filled if absent). Returns the normalized side dict or None if malformed."""
    if not isinstance(obj, dict):
        return None
    axes = obj.get("axis_scores")
    if not isinstance(axes, dict) or not all(a in axes for a in AXES):
        return None
    norm = {a: _clamp01(axes[a]) for a in AXES}
    score = _clamp01(obj.get("score", _composed(norm)))
    reason = str(obj.get("reason", "")).strip()[:300]
    return {"axis_scores": norm, "score": score, "reason": reason}


def _parse_verdict(text: str) -> tuple[dict | None, dict | None, str]:
    """Lenient JSON parse → (A_side, B_side, raw_excerpt). Either side may be None if malformed; raw
    excerpt is kept for the debug path. Tolerant of stray prose around the JSON object."""
    excerpt = (text or "").strip()[:300]
    obj = None
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        m = re.search(r"\{.*\}", text or "", re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
            except (ValueError, TypeError):
                obj = None
    if not isinstance(obj, dict):
        return None, None, excerpt
    return _parse_side(obj.get("A")), _parse_side(obj.get("B")), excerpt


def _aggregate(candidate_scalars: list[float]) -> float:
    """Panel Q = arithmetic mean of per-(judge,order) candidate composed scalars. Continuous in [0,1].

    >>> round(_aggregate([0.85, 0.83, 0.80, 0.82, 0.79, 0.84]), 3)   # strong-and-consistent
    0.822
    >>> _aggregate([0.50])                                  # 1 surviving signal still works
    0.5
    >>> _aggregate([])                                      # all judges failed; caller falls back to 1.0
    0.0
    """
    return statistics.mean(candidate_scalars) if candidate_scalars else 0.0


async def _ask(key: str, model: str, task: str, sol_a: str, sol_b: str) -> tuple[dict | None, dict | None, str]:
    """One call to one model: returns (A_side, B_side, raw_excerpt). Each side is either the normalized
    {axis_scores, score, reason} dict or None on parse/HTTP error."""
    import httpx  # lazy — module stays importable without httpx for logic/tests
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": RELATIVE_RUBRIC},
            {"role": "user", "content": (
                f"Task:\n{task}\n\n=== Solution A ===\n{sol_a[:_DIFF_CAP]}\n\n"
                f"=== Solution B ===\n{sol_b[:_DIFF_CAP]}\n\nScore both A and B per the rubric.")},
        ],
        "temperature": 0.0, "max_tokens": 600,
        "response_format": {"type": "json_object"},  # supported by all three families; coerces JSON
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "HTTP-Referer": "https://agensflow.ai", "X-Title": "AgensFlow Relative Judge"}
    import os
    import sys
    debug = bool(os.environ.get("OPENROUTER_JUDGE_DEBUG"))
    try:
        async with httpx.AsyncClient(timeout=JUDGE_TIMEOUT_S) as client:
            resp = await client.post(OPENROUTER_URL, headers=headers, json=payload)
            if resp.status_code != 200:
                if debug:
                    print(f"[judge {model}] HTTP {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
                return None, None, f"HTTP {resp.status_code}"
            content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
            A, B, excerpt = _parse_verdict(content)
            if debug and (A is None or B is None):
                print(f"[judge {model}] missing-axes / parse fail: {content[:200]!r}", file=sys.stderr)
            return A, B, excerpt
    except Exception as e:  # noqa: BLE001 — tolerant by design (silent unless OPENROUTER_JUDGE_DEBUG)
        if debug:
            print(f"[judge {model}] error: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return None, None, f"error: {type(e).__name__}"


async def _judge(key: str, model: str, task: str, candidate: str, baseline: str) -> dict:
    """One judge, BOTH orders → averaged per-judge candidate Q + per-axis means + raw sides + reasons.
    Orders are: (A=candidate, B=baseline) then (A=baseline, B=candidate). Averaging across orders cancels
    position bias (the same bias control as the categorical scheme, but now on graded floats)."""
    A1, B1, raw1 = await _ask(key, model, task, candidate, baseline)
    A2, B2, raw2 = await _ask(key, model, task, baseline, candidate)
    cand1, base1 = A1, B1  # order 1: A is candidate
    cand2, base2 = B2, A2  # order 2: B is candidate (A and B swapped in the prompt)

    cand_scalars = [_composed(s["axis_scores"]) for s in (cand1, cand2) if s]
    base_scalars = [_composed(s["axis_scores"]) for s in (base1, base2) if s]
    if not cand_scalars:
        return {"model": model, "verdict": "unavailable", "Q_candidate": None, "Q_baseline": None,
                "axis_means_candidate": {}, "axis_means_baseline": {},
                "order1": {"candidate": cand1, "baseline": base1, "raw": raw1},
                "order2": {"candidate": cand2, "baseline": base2, "raw": raw2}}

    def _axis_mean(sides: list[dict | None], axis: str) -> float | None:
        vals = [s["axis_scores"][axis] for s in sides if s]
        return statistics.mean(vals) if vals else None

    return {
        "model": model,
        "verdict": "scored",
        "Q_candidate": statistics.mean(cand_scalars),
        "Q_baseline":  statistics.mean(base_scalars) if base_scalars else None,
        "axis_means_candidate": {a: _axis_mean([cand1, cand2], a) for a in AXES},
        "axis_means_baseline":  {a: _axis_mean([base1, base2], a) for a in AXES},
        "order1": {"candidate": cand1, "baseline": base1},
        "order2": {"candidate": cand2, "baseline": base2},
    }


async def _panel(key: str, models, task: str, candidate: str, baseline: str) -> tuple[float, list]:
    import asyncio
    judges = list(await asyncio.gather(*[_judge(key, m, task, candidate, baseline) for m in models]))
    scored = [j for j in judges if j["verdict"] == "scored"]
    Q = _aggregate([j["Q_candidate"] for j in scored])
    return Q, judges


def _panel_summary(judges: list[dict]) -> dict:
    """Detail block: per-axis means + per-axis disagreement std across surviving judges."""
    scored = [j for j in judges if j["verdict"] == "scored"]
    summary = {"n_scored": len(scored), "n_unavailable": len(judges) - len(scored)}
    if not scored:
        return summary
    for label, key in (("axis_means_candidate", "axis_means_candidate"),
                       ("axis_means_baseline", "axis_means_baseline")):
        summary[label] = {}
        for a in AXES:
            vals = [j[key].get(a) for j in scored if j[key].get(a) is not None]
            summary[label][a] = statistics.mean(vals) if vals else None
    summary["axis_disagreement_std"] = {}
    for a in AXES:
        vals = [j["axis_means_candidate"].get(a) for j in scored if j["axis_means_candidate"].get(a) is not None]
        summary["axis_disagreement_std"][a] = (statistics.pstdev(vals) if len(vals) > 1 else 0.0)
    return summary


def relative_quality_detailed(task: str, candidate_diff: str, candidate_pass: bool,
                              baseline_diff: str, baseline_pass: bool, *,
                              openrouter_key: str | None = None,
                              models=DEFAULT_JUDGE_MODELS) -> tuple[float, dict]:
    """Graded continuous quality of candidate vs static baseline, gated by acceptance. Returns
    (Q in [0,1], detail). Detail carries the per-judge per-axis scores + reasons (the cross-judge
    reason-consensus artifact: users see WHY, per axis, not just a number). Tolerant 1.0 fallback on
    no key / total judge failure (reason records which)."""
    if not candidate_pass:
        return 0.0, {"reason": "candidate failed acceptance", "verdicts": []}
    if not baseline_pass:
        return 1.0, {"reason": "candidate passed; baseline failed (auto-win)", "verdicts": []}
    if not openrouter_key:
        return 1.0, {"reason": "no judge key — success-proxy fallback", "verdicts": []}
    try:
        import asyncio
        Q, judges = asyncio.run(_panel(openrouter_key, models, task, candidate_diff, baseline_diff))
        summary = _panel_summary(judges)
        if summary["n_scored"] == 0:
            return 1.0, {"reason": f"all {len(judges)} judges unavailable — success-proxy fallback",
                         "verdicts": judges}
        cm = summary.get("axis_means_candidate", {}) or {}
        bm = summary.get("axis_means_baseline", {}) or {}
        deltas = [f"{a[:4]} {(cm.get(a) or 0) - (bm.get(a) or 0):+.2f}" for a in AXES if cm.get(a) is not None]
        reason = (f"Q={Q:.3f} over {summary['n_scored']}/{len(judges)} judges  |  "
                  f"per-axis Δ(cand−base): {', '.join(deltas)}")
        return Q, {"reason": reason, **summary, "verdicts": judges}
    except Exception as e:  # noqa: BLE001
        return 1.0, {"reason": f"judge error: {type(e).__name__} — success-proxy fallback", "verdicts": []}


def relative_quality(task: str, candidate_diff: str, candidate_pass: bool,
                     baseline_diff: str, baseline_pass: bool, *,
                     openrouter_key: str | None = None,
                     models=DEFAULT_JUDGE_MODELS) -> float:
    """Just the score (back-compat); see relative_quality_detailed for the per-axis reasons."""
    return relative_quality_detailed(task, candidate_diff, candidate_pass, baseline_diff,
                                     baseline_pass, openrouter_key=openrouter_key, models=models)[0]
