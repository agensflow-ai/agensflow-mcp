"""End-to-end tests for the LangGraph adapter endpoints.

Coverage:
  * /policy/select   — cold-start, idempotency, warm signature
  * /decision/execute — happy path, unknown decision_id, replay opt-in
  * /reward/submit   — idempotent Welford, unknown decision_id
  * /decisions       — pagination, signature filter, tenant isolation
  * /policy/import   — Welford-merge math
  * Full lifecycle    — select → execute → reward → decisions reflects state
"""

from __future__ import annotations

from uuid import UUID

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from agensflow_mcp.app import create_app
from agensflow_mcp.db.session import get_engine, init_db
from agensflow_mcp.db.models import Base


@pytest_asyncio.fixture(autouse=True)
async def _fresh_db():
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield


@pytest_asyncio.fixture
async def client():
    app = create_app()
    await init_db()
    transport = ASGITransport(app=app)
    async with LifespanManager(app):
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def _issue_key(client: AsyncClient) -> str:
    """Issue an anonymous key and return the Bearer value."""
    resp = await client.post("/auth/anonymous")
    assert resp.status_code == 200
    return resp.json()["api_key"]


def _select_body(
    signature: str = "classify_intent",
    pool: list[str] | None = None,
    idem: str = "idem-001",
) -> dict:
    return {
        "context": {
            "signature": signature,
            "langgraph_node": signature,
        },
        "action_pool_keys": pool or ["cheap", "smart"],
        "idempotency_key": idem,
    }


def _execute_body(decision_id: str, action: str = "cheap") -> dict:
    return {
        "decision_id": decision_id,
        "action": action,
        "cost_usd": 0.02,
        "latency_s": 0.4,
        "input_tokens": 100,
        "output_tokens": 50,
        "thinking_tokens": None,
    }


def _reward_body(decision_id: str, quality: float = 0.8) -> dict:
    return {
        "decision_id": decision_id,
        "quality": quality,
        "quality_source": "explicit",
    }


# --------------------------------------------------------------------------- #
# /policy/select
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_select_cold_start_returns_forced_exploration(client: AsyncClient) -> None:
    key = await _issue_key(client)
    resp = await client.post(
        "/langgraph/policy/select",
        json=_select_body(),
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["action"] in ("cheap", "smart")
    assert body["idempotency_hit"] is False
    # Cold-start returns "inf" sentinel string for each arm
    assert body["ucb_scores"]["cheap"] == "inf"
    assert body["ucb_scores"]["smart"] == "inf"
    # decision_id is a UUID string
    UUID(body["decision_id"])


@pytest.mark.asyncio
async def test_select_idempotency_returns_same_decision(client: AsyncClient) -> None:
    """Same idempotency_key ⇒ same decision_id + idempotency_hit=True on retry."""
    key = await _issue_key(client)
    body = _select_body(idem="stable-key-xyz")
    r1 = await client.post(
        "/langgraph/policy/select", json=body,
        headers={"Authorization": f"Bearer {key}"},
    )
    r2 = await client.post(
        "/langgraph/policy/select", json=body,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r1.json()["decision_id"] == r2.json()["decision_id"]
    assert r1.json()["idempotency_hit"] is False
    assert r2.json()["idempotency_hit"] is True


@pytest.mark.asyncio
async def test_select_different_idem_different_decisions(client: AsyncClient) -> None:
    key = await _issue_key(client)
    r1 = await client.post(
        "/langgraph/policy/select",
        json=_select_body(idem="idem-A"),
        headers={"Authorization": f"Bearer {key}"},
    )
    r2 = await client.post(
        "/langgraph/policy/select",
        json=_select_body(idem="idem-B"),
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r1.json()["decision_id"] != r2.json()["decision_id"]


@pytest.mark.asyncio
async def test_select_missing_pool_rejects(client: AsyncClient) -> None:
    key = await _issue_key(client)
    body = _select_body()
    body["action_pool_keys"] = []
    resp = await client.post(
        "/langgraph/policy/select", json=body,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 422  # Pydantic validation: min_length=1


# --------------------------------------------------------------------------- #
# /decision/execute
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_execute_happy_path(client: AsyncClient) -> None:
    key = await _issue_key(client)
    sel = await client.post(
        "/langgraph/policy/select",
        json=_select_body(),
        headers={"Authorization": f"Bearer {key}"},
    )
    did = sel.json()["decision_id"]

    resp = await client.post(
        "/langgraph/decision/execute",
        json=_execute_body(did),
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "executed"


@pytest.mark.asyncio
async def test_execute_unknown_decision_returns_unknown(client: AsyncClient) -> None:
    key = await _issue_key(client)
    resp = await client.post(
        "/langgraph/decision/execute",
        json=_execute_body("00000000-0000-0000-0000-000000000000"),
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "unknown"


@pytest.mark.asyncio
async def test_execute_replay_disabled_by_default(client: AsyncClient) -> None:
    """Default privacy posture: input_messages are NOT persisted."""
    key = await _issue_key(client)
    sel = await client.post(
        "/langgraph/policy/select",
        json=_select_body(),
        headers={"Authorization": f"Bearer {key}"},
    )
    did = sel.json()["decision_id"]

    body = _execute_body(did)
    body["input_messages"] = [{"role": "user", "content": "hello"}]
    body["output_message"] = {"role": "assistant", "content": "hi"}
    resp = await client.post(
        "/langgraph/decision/execute",
        json=body,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200
    # Verify replay row NOT created (replay_enabled is False by default).
    from sqlalchemy import select as _sel
    from agensflow_mcp.db.session import get_session_factory
    from agensflow_mcp.db.models import DecisionReplay

    async with get_session_factory()() as s:
        result = await s.execute(_sel(DecisionReplay))
        assert result.scalar_one_or_none() is None


# --------------------------------------------------------------------------- #
# /reward/submit
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_reward_updates_bandit_stats(client: AsyncClient) -> None:
    key = await _issue_key(client)
    sel = await client.post(
        "/langgraph/policy/select",
        json=_select_body(),
        headers={"Authorization": f"Bearer {key}"},
    )
    did = sel.json()["decision_id"]
    await client.post(
        "/langgraph/decision/execute",
        json=_execute_body(did),
        headers={"Authorization": f"Bearer {key}"},
    )

    resp = await client.post(
        "/langgraph/reward/submit",
        json=_reward_body(did, quality=0.9),
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "rewarded"
    assert body["reward_value"] is not None
    # reward_value = quality * w_q - cost_term * w_c - latency_term * w_l - ...
    # With defaults (q=1.0, c=0.3, l=0.2), and low cost/latency, should be near quality
    assert body["reward_value"] > 0.5


@pytest.mark.asyncio
async def test_reward_idempotent_second_call_does_not_double_count(
    client: AsyncClient,
) -> None:
    """Two /reward/submit calls with the same decision_id ⇒ Welford runs once."""
    key = await _issue_key(client)
    sel = await client.post(
        "/langgraph/policy/select",
        json=_select_body(),
        headers={"Authorization": f"Bearer {key}"},
    )
    did = sel.json()["decision_id"]
    action = sel.json()["action"]

    await client.post(
        "/langgraph/decision/execute",
        json=_execute_body(did, action=action),
        headers={"Authorization": f"Bearer {key}"},
    )
    await client.post(
        "/langgraph/reward/submit",
        json=_reward_body(did, quality=0.9),
        headers={"Authorization": f"Bearer {key}"},
    )
    await client.post(
        "/langgraph/reward/submit",
        json=_reward_body(did, quality=0.9),
        headers={"Authorization": f"Bearer {key}"},
    )

    # Read Action row directly — visits should be 1, not 2
    from sqlalchemy import select as _sel
    from agensflow_mcp.db.session import get_session_factory
    from agensflow_mcp.db.models import Action

    async with get_session_factory()() as s:
        r = await s.execute(_sel(Action).where(Action.action_str == action))
        arow = r.scalar_one()
        assert arow.visits == 1  # not 2


# --------------------------------------------------------------------------- #
# /decisions listing
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_decisions_paginates_and_filters(client: AsyncClient) -> None:
    key = await _issue_key(client)
    # Create 4 decisions across 2 signatures
    for i, sig in enumerate(["sig_a", "sig_a", "sig_b", "sig_b"]):
        sel = await client.post(
            "/langgraph/policy/select",
            json=_select_body(signature=sig, idem=f"idem-{i}"),
            headers={"Authorization": f"Bearer {key}"},
        )
        did = sel.json()["decision_id"]
        await client.post(
            "/langgraph/decision/execute",
            json=_execute_body(did),
            headers={"Authorization": f"Bearer {key}"},
        )

    resp = await client.get(
        "/langgraph/decisions",
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 4
    assert len(body["decisions"]) == 4

    # Filter by signature
    resp = await client.get(
        "/langgraph/decisions?signature=sig_a",
        headers={"Authorization": f"Bearer {key}"},
    )
    body = resp.json()
    assert body["total"] == 2
    assert all(d["signature"] == "sig_a" for d in body["decisions"])


@pytest.mark.asyncio
async def test_tenant_isolation(client: AsyncClient) -> None:
    """One tenant cannot see another's decisions."""
    key_a = await _issue_key(client)
    key_b = await _issue_key(client)

    await client.post(
        "/langgraph/policy/select",
        json=_select_body(idem="A"),
        headers={"Authorization": f"Bearer {key_a}"},
    )
    await client.post(
        "/langgraph/policy/select",
        json=_select_body(idem="B"),
        headers={"Authorization": f"Bearer {key_b}"},
    )

    resp_a = await client.get(
        "/langgraph/decisions",
        headers={"Authorization": f"Bearer {key_a}"},
    )
    resp_b = await client.get(
        "/langgraph/decisions",
        headers={"Authorization": f"Bearer {key_b}"},
    )
    assert resp_a.json()["total"] == 1
    assert resp_b.json()["total"] == 1
    assert (
        resp_a.json()["decisions"][0]["decision_id"]
        != resp_b.json()["decisions"][0]["decision_id"]
    )


# --------------------------------------------------------------------------- #
# /policy/import
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_policy_import_merges_stats(client: AsyncClient) -> None:
    key = await _issue_key(client)
    resp = await client.post(
        "/langgraph/policy/import",
        json={
            "policy": {
                "warm_signature": {
                    "cheap": {
                        "visits": 20,
                        "reward_mean": 0.7,
                        "reward_m2": 1.5,
                        "failure_count": 0,
                    },
                    "smart": {
                        "visits": 15,
                        "reward_mean": 0.85,
                        "reward_m2": 1.2,
                        "failure_count": 1,
                    },
                }
            }
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["signatures_merged"] == 1
    assert body["actions_merged"] == 2

    # Now /policy/select on that signature should route to "smart" (higher mean)
    sel = await client.post(
        "/langgraph/policy/select",
        json=_select_body(signature="warm_signature", idem="post-import"),
        headers={"Authorization": f"Bearer {key}"},
    )
    # Both arms are warm (n_visits > 0), so UCB picks the argmax by mean+bonus
    assert sel.json()["action"] in ("cheap", "smart")
    # Neither should show "inf" — both have visits after import
    assert sel.json()["ucb_scores"]["cheap"] != "inf"
    assert sel.json()["ucb_scores"]["smart"] != "inf"


# --------------------------------------------------------------------------- #
# Full lifecycle
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_policy_export_returns_import_compatible_shape(
    client: AsyncClient,
) -> None:
    """Export should return the exact shape /policy/import accepts, and a
    round-trip (import → export → re-import into a fresh tenant) should
    reconstruct the same stats."""
    key = await _issue_key(client)

    # Seed a policy via /import
    seed = {
        "warm_signature_a": {
            "cheap": {"visits": 20, "reward_mean": 0.7, "reward_m2": 1.5,
                       "failure_count": 0},
            "smart": {"visits": 15, "reward_mean": 0.85, "reward_m2": 1.2,
                       "failure_count": 1},
        },
        "warm_signature_b": {
            "fast": {"visits": 30, "reward_mean": 0.6, "reward_m2": 2.0,
                      "failure_count": 2},
        },
    }
    r = await client.post(
        "/langgraph/policy/import",
        json={"policy": seed},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 200
    assert r.json()["signatures_merged"] == 2
    assert r.json()["actions_merged"] == 3

    # Export it back
    r = await client.get(
        "/langgraph/policy/export",
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 200
    exported = r.json()
    assert exported["n_signatures"] == 2
    assert exported["n_actions"] == 3
    policy = exported["policy"]
    assert set(policy) == {"warm_signature_a", "warm_signature_b"}
    assert set(policy["warm_signature_a"]) == {"cheap", "smart"}
    # Round-trip: import into a fresh tenant, export again, compare
    key2 = await _issue_key(client)
    r = await client.post(
        "/langgraph/policy/import",
        json={"policy": policy},
        headers={"Authorization": f"Bearer {key2}"},
    )
    assert r.status_code == 200
    r = await client.get(
        "/langgraph/policy/export",
        headers={"Authorization": f"Bearer {key2}"},
    )
    round_tripped = r.json()["policy"]
    # Stats should match the original after single import (Welford-merge from
    # zeroed state is identity on the imported values).
    for sig, arms in seed.items():
        for arm, stats in arms.items():
            got = round_tripped[sig][arm]
            assert got["visits"] == stats["visits"]
            assert abs(got["reward_mean"] - stats["reward_mean"]) < 1e-6
            assert abs(got["reward_m2"] - stats["reward_m2"]) < 1e-6


@pytest.mark.asyncio
async def test_policy_export_empty_tenant(client: AsyncClient) -> None:
    key = await _issue_key(client)
    r = await client.get(
        "/langgraph/policy/export",
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["n_signatures"] == 0
    assert body["n_actions"] == 0
    assert body["policy"] == {}


@pytest.mark.asyncio
async def test_full_lifecycle_shows_up_in_decisions(client: AsyncClient) -> None:
    key = await _issue_key(client)
    sel = await client.post(
        "/langgraph/policy/select",
        json=_select_body(),
        headers={"Authorization": f"Bearer {key}"},
    )
    did = sel.json()["decision_id"]
    action = sel.json()["action"]

    await client.post(
        "/langgraph/decision/execute",
        json=_execute_body(did, action=action),
        headers={"Authorization": f"Bearer {key}"},
    )
    await client.post(
        "/langgraph/reward/submit",
        json=_reward_body(did, quality=0.75),
        headers={"Authorization": f"Bearer {key}"},
    )

    resp = await client.get(
        "/langgraph/decisions",
        headers={"Authorization": f"Bearer {key}"},
    )
    body = resp.json()
    assert body["total"] == 1
    dec = body["decisions"][0]
    assert dec["decision_id"] == did
    assert dec["status"] == "rewarded"
    assert dec["action"] == action
    assert dec["quality"] == 0.75
    assert dec["reward_value"] is not None
    assert dec["cost_usd"] == 0.02
    assert dec["latency_s"] == 0.4
    assert dec["rewarded_at"] is not None
