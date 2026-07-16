"""POST /record — wired outcome recording with BYOK judge branching."""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from agensflow_mcp.auth.middleware import CurrentUser, get_current_user
from agensflow_mcp.auth.rate_limit import check_rate
from agensflow_mcp.db import policy_graph as pg
from agensflow_mcp.db.session import get_session_factory
from agensflow_mcp.engine.byok_judge import call_judge
from agensflow_mcp.engine.pricing import cost_micro_usd, cost_usd
from agensflow_mcp.engine.reward import RewardInputs, compute_reward
from agensflow_mcp.http_routes.byok import load_byok_plaintext

log = structlog.get_logger()

router = APIRouter()


@router.post("/record")
async def record(
    req: Request,
    user: CurrentUser = Depends(get_current_user),
) -> JSONResponse:
    check_rate(req, user.user_id, user.tier, "record")
    payload = await req.json()

    try:
        signature_str = payload["signature_str"]
        action_str = payload["action_str"]
        session_id = payload["session_id"]
        agent_id = payload["agent_id"]
        agent_type = payload["agent_type"]
        tokens = payload.get("tokens", {}) or {}
        model_id = payload.get("model_id", "_default")
        success = bool(payload.get("success", True))
        retries = int(payload.get("retries", 0))
        # Wall-clock of the dispatch (optional). Accept latency_ms or
        # latency_s; feeds the reward's latency term so the substrate can
        # prefer faster configs at equal quality.
        if "latency_ms" in payload:
            latency_s = float(payload["latency_ms"]) / 1000.0
        else:
            latency_s = float(payload.get("latency_s", 0.0) or 0.0)
    except KeyError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"missing required field: {exc.args[0]}",
        ) from exc

    tokens_input = int(tokens.get("input", 0))
    tokens_output = int(tokens.get("output", 0))
    tokens_cache_creation = int(tokens.get("cache_creation", 0))
    tokens_cache_read = int(tokens.get("cache_read", 0))

    # cost_usd override: when the caller has measured the real dispatch
    # cost directly (e.g. a benchmark harness reading --output-format json),
    # it can pass `cost_usd` and we use it verbatim instead of estimating
    # from tokens × model price. Falls back to token-based estimation.
    if payload.get("cost_usd") is not None:
        cost_dollars = float(payload["cost_usd"])
        micro = int(round(cost_dollars * 1_000_000))
    else:
        micro = cost_micro_usd(
            model_id=model_id,
            input_tokens=tokens_input,
            output_tokens=tokens_output,
            cache_creation_tokens=tokens_cache_creation,
            cache_read_tokens=tokens_cache_read,
        )
        cost_dollars = cost_usd(
            model_id=model_id,
            input_tokens=tokens_input,
            output_tokens=tokens_output,
            cache_creation_tokens=tokens_cache_creation,
            cache_read_tokens=tokens_cache_read,
        )

    # Quality signal precedence:
    #   1. caller-supplied verifier_signal (verified single-judge proxy)
    #   2. BYOK judge call (if user registered an OpenRouter key)
    #   3. binary success/failure fallback
    quality_signal: float
    quality_source: str
    if "verifier_signal" in payload:
        quality_signal = float(payload["verifier_signal"])
        quality_source = "verifier"
    else:
        byok_quality: float | None = None
        task_description = payload.get("task_description")
        sub_agent_output = payload.get("sub_agent_output")
        if task_description and sub_agent_output:
            factory = get_session_factory()
            async with factory() as session:
                openrouter_key = await load_byok_plaintext(session, user.user_id)
            if openrouter_key:
                judge_result = await call_judge(
                    openrouter_key=openrouter_key,
                    model=payload.get("byok_judge_model", "anthropic/claude-haiku-4.5"),
                    task_description=task_description,
                    sub_agent_output=sub_agent_output,
                )
                if judge_result is not None:
                    byok_quality = judge_result.score
        if byok_quality is not None:
            quality_signal = byok_quality
            quality_source = "byok"
        else:
            quality_signal = 1.0 if success else 0.0
            quality_source = "success_proxy"

    # Free-tier reward. Private-tier penalties are handled by the enterprise
    # overlay via its own follow-on endpoint. Public /record only reads free-tier
    # fields; anything else in the payload is silently ignored here.
    reward = compute_reward(
        RewardInputs(
            success=success,                       # acceptance gate — a failed dispatch scores Q=0
            verifier_signal=quality_signal,
            cost_usd=cost_dollars,
            latency_s=latency_s,
            output_tokens=tokens_output,
        )
    )

    factory = get_session_factory()
    async with factory() as session:
        try:
            event = await pg.record_dispatch_outcome(
                session,
                user_id=user.user_id,
                signature_str=signature_str,
                action_str=action_str,
                reward=reward,
                quality_signal=quality_signal,
                success=success,
                retries=retries,
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                tokens_cache_creation=tokens_cache_creation,
                tokens_cache_read=tokens_cache_read,
                cost_micro_usd=micro,
                session_id=session_id,
                agent_id=agent_id,
                agent_type=agent_type,
            )
            await session.commit()
            event_id = event.id
        except Exception:
            await session.rollback()
            raise

    log.info(
        "outcome.record",
        user_id=user.user_id,
        signature_str=signature_str,
        action_str=action_str,
        success=success,
        retries=retries,
        cost_usd=cost_dollars,
        reward=reward,
        quality_source=quality_source,
        event_id=event_id,
    )

    headers: dict[str, str] = {}
    if user.new_api_key:
        headers["X-AgensFlow-Api-Key"] = user.new_api_key

    return JSONResponse(
        {
            "status": "recorded",
            "event_id": event_id,
            "reward": reward,
            "cost_usd": cost_dollars,
            "quality_source": quality_source,
        },
        headers=headers,
    )
