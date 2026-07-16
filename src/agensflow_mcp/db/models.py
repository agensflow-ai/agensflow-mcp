"""SQLAlchemy models for the AgensFlow MCP policy graph.

Tables:
  users          — API-key auth, optional GitHub link (Stage 2), Pro flag
  signatures     — folded task signatures observed per user
  actions        — (signature x action) bandit statistics
  outcome_events — append-only event log of all completed dispatches
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import CHAR, TypeDecorator


class GUID(TypeDecorator):
    """Platform-independent UUID: CHAR(36) on SQLite, native UUID on Postgres.

    We store UUIDs as strings so SQLite dev + Postgres prod share the same schema
    without a driver-specific adapter dance."""

    impl = CHAR
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import UUID as PG_UUID
            return dialect.type_descriptor(PG_UUID(as_uuid=True))
        return dialect.type_descriptor(CHAR(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if dialect.name == "postgresql":
            return value if isinstance(value, UUID) else UUID(str(value))
        return str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if isinstance(value, UUID) else UUID(str(value))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    """One row per API key. Anonymous users get auto-issued keys.

    Stage 1: anonymous API key + optional BYOK judge key (hashed).
    Stage 2 (deferred): github_id, email, oauth_provider populated on GitHub sign-in.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Deterministic lookup hash (sha256) for O(log n) key matching;
    # argon2 hash is the verification credential.
    api_key_lookup: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    api_key_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), default="write", nullable=False)
    # Optional BYOK — user pastes their own OpenRouter key for RJ reward signal.
    byok_judge_key_hash: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Pro / tier flags (default Free).
    is_pro: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_enterprise: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Opt-in dashboard replay: when True, LangGraph adapter's /decision/execute
    # requests are allowed to persist input_messages + output_message. Default
    # False (privacy-preserving); tenants opt in per-tenant via account settings.
    replay_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Stage 2 placeholders (nullable from day 1 so OAuth lands without migration).
    github_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    oauth_provider: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    signatures: Mapped[list["Signature"]] = relationship(back_populates="user")


class Signature(Base):
    """A folded task signature observed for one user.

    The folded tuple is stored as a stable string (sorted-key JSON-ish encoding)
    so we can hit it with a single equality lookup. The raw tuple components
    can be reconstructed when needed.
    """

    __tablename__ = "signatures"
    __table_args__ = (
        UniqueConstraint("user_id", "signature_str", name="uq_user_signature"),
        Index("ix_signatures_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    signature_str: Mapped[str] = mapped_column(String(512), nullable=False)

    # Optional human-readable regime label (the first signature element).
    regime: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Aggregate counters at signature level.
    total_visits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    user: Mapped[User] = relationship(back_populates="signatures")
    actions: Mapped[list["Action"]] = relationship(back_populates="signature")


class Action(Base):
    """Bandit statistics for one (signature, action) pair.

    UCB selects the action maximising:
        mean_reward + c * sqrt(ln(N_signature) / visits)
    Welford's algorithm keeps running mean + M2 (for variance) without
    storing every reward.
    """

    __tablename__ = "actions"
    __table_args__ = (
        UniqueConstraint("signature_id", "action_str", name="uq_signature_action"),
        Index("ix_actions_signature_id", "signature_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signature_id: Mapped[int] = mapped_column(
        ForeignKey("signatures.id", ondelete="CASCADE"), nullable=False
    )
    # Encoded action string, e.g. "subagent_type=Explore|skill=concise|model=haiku|skip=verifier"
    action_str: Mapped[str] = mapped_column(String(255), nullable=False)

    visits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reward_mean: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    reward_m2: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)  # Welford M2
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    signature: Mapped[Signature] = relationship(back_populates="actions")


class OutcomeEvent(Base):
    """Append-only event log of completed dispatches.

    Stores only metrics + identifiers — never task prompts, never sub-agent
    output text. Privacy guarantee: this table is queryable for analytics
    without exposing user task content.
    """

    __tablename__ = "outcome_events"
    __table_args__ = (
        Index("ix_outcome_events_user_id_ts", "user_id", "ts"),
        Index("ix_outcome_events_signature_id", "signature_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    signature_id: Mapped[int] = mapped_column(
        ForeignKey("signatures.id", ondelete="CASCADE"), nullable=False
    )
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"), nullable=False
    )

    # Token usage (from Anthropic per-turn usage objects).
    tokens_input: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_output: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_cache_creation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_cache_read: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Computed cost in micro-USD (× 1e6 to keep it integer).
    cost_micro_usd: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Outcome signals.
    success: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    retries: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quality_signal: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    reward: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # Private-tier observability signals live in a companion table defined by
    # the enterprise overlay (if installed). Free-tier OutcomeEvent stays lean.

    # Identifiers carried over from Claude Code hook payload — useful for
    # cross-referencing without ever needing the task prompt text.
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_type: Mapped[str] = mapped_column(String(64), nullable=False)

    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class AuditEvent(Base):
    """Append-only audit log of identity / scope changes.

    Captures who did what, when. No task content ever lands here — only
    operational events (key issued, BYOK registered, tier upgraded, etc).
    Compliance-grade trail for the eventual enterprise tier.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_user_id_ts", "user_id", "ts"),
        Index("ix_audit_events_kind_ts", "kind", "ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # kind ∈ {api_key.issued, api_key.rotated, byok.registered, byok.removed,
    #          tier.upgraded, tier.downgraded, rate_limit.hit, ...}
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    # IP address (or "internal" for system events). Null when not applicable.
    actor_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Free-form details (small JSON-ish blob). Keep small — this is audit not analytics.
    details: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class DecisionRecord(Base):
    """One row per LangGraph routing decision.

    Life-cycle: selected → executed → rewarded. Every transition is idempotent
    by decision_id; the initial select is idempotent by (user_id, idempotency_key)
    so client-side retries never double-create.
    """

    __tablename__ = "decision_records"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_user_idem"),
        Index("ix_decision_records_user_sig_ts", "user_id", "signature_id", "selected_at"),
        Index("ix_decision_records_user_status", "user_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(GUID, primary_key=True, default=uuid4)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    signature_id: Mapped[int] = mapped_column(
        ForeignKey("signatures.id", ondelete="CASCADE"), nullable=False
    )
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"), nullable=False
    )

    # Opaque action key from the client's declared pool.
    action: Mapped[str] = mapped_column(String(64), nullable=False)

    # selected | executed | rewarded — advances monotonically.
    status: Mapped[str] = mapped_column(String(16), nullable=False)

    # Client-supplied hash so repeated /policy/select with the same context
    # returns the same decision_id instead of allocating a new one.
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)

    # Contract version so future schema evolution stays safe.
    contract_version: Mapped[str] = mapped_column(String(8), nullable=False, default="v1")

    # Execution metrics — nullable until /decision/execute lands.
    cost_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    latency_s: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    tokens_input: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    tokens_output: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    thinking_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Quality (client-supplied 0-1) vs reward_value (server-computed scalar). Kept
    # separate so cost/latency penalties don't get conflated with judge quality.
    quality: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    reward_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quality_reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Split error into message + machine-readable type. `error_type` uses a small
    # controlled vocabulary ("timeout", "rate_limit", "provider_error", "cancelled").
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # Frozen at select-time for audit / dashboard display (JSON strings — SQLite +
    # Postgres portable). policy_snapshot = {"n_visits", "reward_mean", ...};
    # ucb_scores = {action_key: ucb1_at_decision, ...}.
    policy_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    ucb_scores_json: Mapped[str] = mapped_column(Text, nullable=False)

    selected_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    executed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    rewarded_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class DecisionReplay(Base):
    """Opt-in per-tenant: input + output messages for a decision, for dashboard replay.

    Only populated when User.replay_enabled is True. Separated from DecisionRecord so
    the default privacy posture ("we don't store your prompts") holds unchanged for
    tenants who don't opt in.
    """

    __tablename__ = "decision_replays"

    decision_id: Mapped[UUID] = mapped_column(
        GUID, ForeignKey("decision_records.id", ondelete="CASCADE"), primary_key=True
    )
    # Both stored as JSON-encoded strings so the schema is SQLite + Postgres portable.
    input_messages: Mapped[str] = mapped_column(Text, nullable=False)
    output_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
