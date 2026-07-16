"""Pydantic contracts for the LangGraph adapter endpoints.

MIRROR of `agensflow_langgraph/contracts.py` in the OSS client package. A shared
JSON fixture test in both repos catches drift. Every model carries
`contract_version: Literal["v1"]` so schema evolution stays safe.

Field-naming rule: only generic names. Never private-tier vocabulary. Enterprise
overlays may compute richer signals internally and store them in companion
tables, but they never surface via these public models.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- #
# Client → server
# --------------------------------------------------------------------------- #


class NodeContext(BaseModel):
    contract_version: Literal["v1"] = "v1"
    signature: str = Field(..., max_length=512)
    langgraph_node: Optional[str] = Field(default=None, max_length=128)
    checkpoint_ns_canonical: Optional[str] = Field(default=None, max_length=512)
    thread_id: Optional[str] = Field(default=None, max_length=128)
    step: Optional[int] = None


class RoutingRequest(BaseModel):
    contract_version: Literal["v1"] = "v1"
    context: NodeContext
    action_pool_keys: list[str] = Field(..., min_length=1, max_length=64)
    idempotency_key: str = Field(..., max_length=128)


class ExecutionResult(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decision_id: UUID
    action: str = Field(..., max_length=64)
    cost_usd: float = Field(..., ge=0.0)
    latency_s: float = Field(..., ge=0.0)
    input_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
    thinking_tokens: Optional[int] = Field(default=None, ge=0)
    input_messages: Optional[list[dict]] = None
    output_message: Optional[dict] = None
    error: Optional[str] = None
    error_type: Optional[str] = Field(default=None, max_length=32)
    langsmith_run_id: Optional[str] = Field(default=None, max_length=64)


class RewardSubmission(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decision_id: UUID
    quality: float = Field(..., ge=0.0, le=1.0)
    quality_source: Literal["explicit", "verifier", "judge"]
    quality_axes: Optional[dict[str, float]] = None
    quality_reasoning: Optional[str] = None


class PolicyImportRequest(BaseModel):
    contract_version: Literal["v1"] = "v1"
    # {signature_str: {action_key: {visits, reward_mean, reward_m2, failure_count}}}
    policy: dict[str, dict[str, dict[str, float]]]
    source_hash: Optional[str] = Field(default=None, max_length=64)


# --------------------------------------------------------------------------- #
# Server → client
# --------------------------------------------------------------------------- #


class RoutingResponse(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decision_id: UUID
    action: str
    policy_snapshot: dict[str, float]
    # Values are floats; the string "inf" represents an unexplored arm (cold-start priority).
    ucb_scores: dict[str, float | str]
    reasoning: str
    idempotency_hit: bool


class ExecutionAck(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decision_id: UUID
    status: Literal["executed", "unknown"]


class RewardAck(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decision_id: UUID
    status: Literal["rewarded", "unknown"]
    reward_value: Optional[float] = None


class DecisionRecordPublic(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decision_id: UUID
    signature: str
    action: str
    status: Literal["selected", "executed", "rewarded"]
    quality: Optional[float] = None
    reward_value: Optional[float] = None
    cost_usd: Optional[float] = None
    latency_s: Optional[float] = None
    tokens_input: Optional[int] = None
    tokens_output: Optional[int] = None
    thinking_tokens: Optional[int] = None
    error_type: Optional[str] = None
    selected_at: datetime
    executed_at: Optional[datetime] = None
    rewarded_at: Optional[datetime] = None


class DecisionListResponse(BaseModel):
    contract_version: Literal["v1"] = "v1"
    decisions: list[DecisionRecordPublic]
    total: int


class PolicyImportResponse(BaseModel):
    contract_version: Literal["v1"] = "v1"
    signatures_merged: int
    actions_merged: int


class PolicyExportResponse(BaseModel):
    """Tenant's current policy in the exact shape /policy/import accepts.

    Enables round-trip (export → save to JSON → import into another tenant)
    for warm-start distribution."""

    contract_version: Literal["v1"] = "v1"
    policy: dict[str, dict[str, dict[str, float]]]
    n_signatures: int
    n_actions: int
