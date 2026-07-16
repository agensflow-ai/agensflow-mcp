"""BYOK judge — single-judge OpenRouter call for free-tier opt-in users.

When a free-tier user has registered a BYOK OpenRouter key, /record can
call the judge for an actual quality score instead of using the verifier-
output proxy. The user pays OpenRouter directly (we never see their
spend; their key is hashed at rest).

Day 3 scope: single-judge call. Cross-family ensemble (Pro tier) wires
in Day 4.

PRODUCT vs BENCHMARK — INTENTIONAL difference: production /record scores ONE
dispatch's quality ABSOLUTELY with this single BYOK judge (there is no baseline to
compare against in production). The benchmark/experiment instead uses the RELATIVE,
baseline-anchored cross-family 3-judge panel in `relative_judge.py` (candidate diff vs
the static anchor, both orders, majority) — appropriate because the benchmark compares
configs head-to-head against a fixed baseline. Same reward formula + `verifier_signal`
slot; different quality SOURCE.

Failure modes are intentionally tolerant: if the judge call times out
or returns garbage, we fall back to verifier output. The whole point is
to make the loop robust to judge unreliability.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Optional

import httpx
import structlog

log = structlog.get_logger()

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
JUDGE_TIMEOUT_S = 15.0

# Minimal rubric — tightened iteratively as we collect Pro-tier feedback.
JUDGE_RUBRIC = """You are evaluating an AI sub-agent's response to a task.

Score quality on a scale of 0.0 to 1.0 where:
  1.0 = output addresses the task completely and correctly
  0.7 = output is mostly correct with minor gaps
  0.4 = output is partially correct or missing important elements
  0.0 = output is wrong, off-topic, or empty

Respond with ONLY a JSON object: {"score": <float>, "rationale": "<one sentence>"}.
"""


@dataclass(frozen=True)
class JudgeResult:
    score: float
    rationale: str


_SCORE_RE = re.compile(r'"score"\s*:\s*([0-9.]+)')


def _parse_score(text: str) -> Optional[JudgeResult]:
    """Lenient JSON parsing — judges sometimes wrap output in prose."""
    # Try strict JSON first.
    try:
        obj = json.loads(text)
        score = float(obj.get("score", -1))
        rationale = str(obj.get("rationale", ""))
        if 0.0 <= score <= 1.0:
            return JudgeResult(score=score, rationale=rationale[:200])
    except (ValueError, TypeError):
        pass

    # Fall back: grep for a "score": <float> anywhere in the response.
    m = _SCORE_RE.search(text)
    if m:
        try:
            score = float(m.group(1))
            if 0.0 <= score <= 1.0:
                return JudgeResult(score=score, rationale="(rationale parse fallback)")
        except ValueError:
            pass

    return None


async def call_judge(
    *,
    openrouter_key: str,
    model: str,
    task_description: str,
    sub_agent_output: str,
) -> Optional[JudgeResult]:
    """Hit OpenRouter for a quality score. Returns None on any failure.

    Caller falls back to verifier output on None so the reward path is
    robust to judge unavailability.
    """
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": JUDGE_RUBRIC},
            {
                "role": "user",
                "content": (
                    f"Task description:\n{task_description}\n\n"
                    f"Sub-agent output:\n{sub_agent_output}\n\n"
                    "Score the output:"
                ),
            },
        ],
        "temperature": 0.0,
        "max_tokens": 256,
    }
    headers = {
        "Authorization": f"Bearer {openrouter_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://agensflow.ai",
        "X-Title": "AgensFlow BYOK Judge",
    }

    try:
        async with httpx.AsyncClient(timeout=JUDGE_TIMEOUT_S) as client:
            resp = await client.post(OPENROUTER_URL, headers=headers, json=payload)
            if resp.status_code != 200:
                # Log only the status code, never the response body.
                # OpenRouter error responses sometimes echo the request
                # payload back, which would indirectly log user content.
                # Status code alone is enough to diagnose rate limits,
                # auth issues, model-not-found, etc.
                log.warning(
                    "byok_judge.http_error",
                    status=resp.status_code,
                )
                return None
            data = resp.json()
            content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            if not content:
                return None
            return _parse_score(content)
    except httpx.TimeoutException:
        log.warning("byok_judge.timeout", model=model)
        return None
    except Exception as exc:  # noqa: BLE001
        log.warning("byok_judge.error", type=type(exc).__name__, msg=str(exc)[:200])
        return None
