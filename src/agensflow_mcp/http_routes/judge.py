"""POST /judge/relative — free-tier 3-judge cross-family panel over HTTP.

Serves Claude Code / codex clients that want panel-graded quality without
shipping an adapter. Uses the tenant's BYOK OpenRouter key (registered via
`/auth/byok`). Judge model IDs are caller-supplied per request — the server
does not hardcode them.

Request:
    candidate: str       — the candidate solution / answer / diff text
    baseline: str        — the reference (baseline) text to compare against
    task: str            — brief task description (goes into the rubric)
    candidate_pass: bool — did the candidate pass acceptance? (gates quality to 0)
    baseline_pass: bool  — did the baseline pass? (auto-win for candidate if False)
    judge_models: list[str] | None
                         — 3 OpenRouter model ids for the panel; defaults to
                           `engine.relative_judge.DEFAULT_JUDGE_MODELS`
    axes: list[str] | None
                         — currently ignored (fixed rubric); reserved for a v1.3
                           per-tenant rubric-customization feature

Response:
    quality: float           — panel Q in [0,1], continuous
    per_axis: dict[str, float] — mean per-axis scores across surviving judges
    per_axis_baseline: dict[str, float]  — same, for the baseline side
    reason: str              — short human-readable summary
    n_scored: int            — how many judges returned valid scores
    n_unavailable: int       — how many judges failed / returned malformed JSON
"""

from __future__ import annotations

from typing import Literal, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from agensflow_mcp.auth.middleware import CurrentUser, get_current_user
from agensflow_mcp.auth.rate_limit import check_rate
from agensflow_mcp.db.session import get_session_factory
from agensflow_mcp.engine.relative_judge import (
    DEFAULT_JUDGE_MODELS,
    relative_quality_detailed,
)
from agensflow_mcp.http_routes.byok import load_byok_plaintext

log = structlog.get_logger()

router = APIRouter()


class JudgeRelativeRequest(BaseModel):
    contract_version: Literal["v1"] = "v1"
    task: str = Field(..., description="brief task description; goes into the rubric prompt")
    candidate: str = Field(..., description="candidate solution / answer / diff text")
    baseline: str = Field(..., description="reference (baseline) text to compare against")
    candidate_pass: bool = Field(default=True)
    baseline_pass: bool = Field(default=True)
    judge_models: Optional[list[str]] = Field(
        default=None,
        description="3 OpenRouter model IDs for the panel; defaults to the module's built-in list",
        min_length=1,
        max_length=7,
    )


class JudgeRelativeResponse(BaseModel):
    contract_version: Literal["v1"] = "v1"
    quality: float
    per_axis: dict[str, float]
    per_axis_baseline: dict[str, float]
    reason: str
    n_scored: int
    n_unavailable: int


@router.post("/judge/relative", response_model=JudgeRelativeResponse)
async def judge_relative(
    req: Request,
    body: JudgeRelativeRequest,
    user: CurrentUser = Depends(get_current_user),
) -> JudgeRelativeResponse:
    """Score `candidate` vs `baseline` via a 3-judge cross-family OpenRouter panel."""
    check_rate(req, user.user_id, user.tier, "judge_relative")

    # Fetch the tenant's BYOK OpenRouter key.
    factory = get_session_factory()
    async with factory() as session:
        openrouter_key = await load_byok_plaintext(session, user.user_id)
    if not openrouter_key:
        raise HTTPException(
            status_code=400,
            detail="/judge/relative requires a BYOK OpenRouter key; register via POST /auth/byok",
        )

    models = tuple(body.judge_models) if body.judge_models else DEFAULT_JUDGE_MODELS

    quality, detail = relative_quality_detailed(
        task=body.task,
        candidate_diff=body.candidate,
        candidate_pass=body.candidate_pass,
        baseline_diff=body.baseline,
        baseline_pass=body.baseline_pass,
        openrouter_key=openrouter_key,
        models=models,
    )

    per_axis = {
        k: float(v) if v is not None else 0.0
        for k, v in (detail.get("axis_means_candidate") or {}).items()
    }
    per_axis_baseline = {
        k: float(v) if v is not None else 0.0
        for k, v in (detail.get("axis_means_baseline") or {}).items()
    }

    return JudgeRelativeResponse(
        quality=quality,
        per_axis=per_axis,
        per_axis_baseline=per_axis_baseline,
        reason=str(detail.get("reason", "")),
        n_scored=int(detail.get("n_scored", 0)),
        n_unavailable=int(detail.get("n_unavailable", 0)),
    )
