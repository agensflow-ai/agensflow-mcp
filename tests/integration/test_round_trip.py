"""End-to-end integration: auth → route → record → policy.

Verifies the wired Day 2 flow against an in-memory SQLite.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from agensflow_mcp.app import create_app
from agensflow_mcp.db.session import get_engine, init_db
from agensflow_mcp.db.models import Base


@pytest_asyncio.fixture(autouse=True)
async def _fresh_db():
    """Drop + create tables before each test for isolation."""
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


def _pretooluse_payload(
    description: str = "Triage CI failures",
    prompt: str = "Look at yesterday's CI failures and triage them",
    subagent_type: str = "general-purpose",
    effort: str = "high",
) -> dict:
    return {
        "session_id": "test-session-001",
        "tool_name": "Agent",
        "tool_input": {
            "description": description,
            "prompt": prompt,
            "subagent_type": subagent_type,
        },
        "effort": {"level": effort},
        "tool_use_id": "toolu_test_001",
    }


@pytest.mark.asyncio
async def test_anonymous_route_auto_issues_api_key(client: AsyncClient) -> None:
    """Calling /route without an Authorization header issues a fresh key."""
    resp = await client.post("/route", json=_pretooluse_payload())
    assert resp.status_code == 200
    # Auto-issued key in response header.
    assert "X-AgensFlow-Api-Key" in resp.headers
    assert resp.headers["X-AgensFlow-Api-Key"].startswith("agf_")
    body = resp.json()
    assert "_agensflow" in body
    assert "signature_str" in body["_agensflow"]
    assert "action_str" in body["_agensflow"]


@pytest.mark.asyncio
async def test_full_round_trip(client: AsyncClient) -> None:
    """Auth → interleaved route+record → UCB explores variants → policy reflects state.

    Mirrors real usage: each /route is followed by /record before the next
    /route. UCB then has visit counts to drive force-exploration of the
    unvisited variant.
    """
    # 1. Issue a key explicitly.
    auth_resp = await client.post("/auth/anonymous")
    assert auth_resp.status_code == 200
    api_key = auth_resp.json()["api_key"]
    headers = {"Authorization": f"Bearer {api_key}"}

    # 2. Run 4 interleaved route+record cycles on the same task type.
    decisions = []
    for i in range(4):
        # /route
        r = await client.post("/route", json=_pretooluse_payload(), headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        decisions.append(body["_agensflow"])

        # /record matching it
        d = body["_agensflow"]
        record_payload = {
            "signature_str": d["signature_str"],
            "action_str": d["action_str"],
            "session_id": f"test-session-{i}",
            "agent_id": f"agent-{i}",
            "agent_type": d["action_str"].replace("subagent=", ""),
            "tokens": {
                "input": 100,
                "output": 50,
                "cache_creation": 0,
                "cache_read": 0,
            },
            "model_id": "claude-haiku-4-5",
            "success": True,
            "retries": 0,
        }
        rr = await client.post("/record", json=record_payload, headers=headers)
        assert rr.status_code == 200, rr.text
        assert rr.json()["status"] == "recorded"

    # All decisions should be on the SAME signature.
    sig_strs = {d["signature_str"] for d in decisions}
    assert len(sig_strs) == 1, "same task type must produce same signature"

    # Force-exploration: after the first /record updates one variant's visit
    # count, the next /route's UCB sees the other variant at visits=0 and
    # picks it (+inf score). By cycle 2, both variants should have appeared.
    chosen_actions = {d["action_str"] for d in decisions}
    assert len(chosen_actions) >= 2, (
        f"UCB should explore both pool variants once outcomes feed back; "
        f"got only {chosen_actions}"
    )

    # 3. Policy reflects 4 total visits across actions on one signature.
    pol = await client.get("/policy/me", headers=headers)
    assert pol.status_code == 200
    body = pol.json()
    assert body["tier"] == "free"
    assert len(body["signatures"]) == 1
    sig = body["signatures"][0]
    assert sig["total_visits"] == 4
    total_action_visits = sum(a["visits"] for a in sig["actions"])
    assert total_action_visits == 4


@pytest.mark.asyncio
async def test_different_regimes_produce_different_signatures(client: AsyncClient) -> None:
    auth_resp = await client.post("/auth/anonymous")
    headers = {"Authorization": f"Bearer {auth_resp.json()['api_key']}"}

    triage_resp = await client.post(
        "/route",
        json=_pretooluse_payload(description="Triage CI", prompt="CI failure triage"),
        headers=headers,
    )
    review_resp = await client.post(
        "/route",
        json=_pretooluse_payload(description="PR review", prompt="Review this pull request"),
        headers=headers,
    )

    assert triage_resp.json()["_agensflow"]["signature_str"] != (
        review_resp.json()["_agensflow"]["signature_str"]
    )


@pytest.mark.asyncio
async def test_invalid_api_key_falls_through_to_auto_issue(client: AsyncClient) -> None:
    """Bad token → auto-issue a fresh one (don't 401 on writes)."""
    resp = await client.post(
        "/route",
        json=_pretooluse_payload(),
        headers={"Authorization": "Bearer agf_definitely_not_real"},
    )
    assert resp.status_code == 200
    assert "X-AgensFlow-Api-Key" in resp.headers


@pytest.mark.asyncio
async def test_record_missing_required_field_returns_400(client: AsyncClient) -> None:
    auth_resp = await client.post("/auth/anonymous")
    headers = {"Authorization": f"Bearer {auth_resp.json()['api_key']}"}

    bad_payload = {
        "signature_str": "{}",
        # missing action_str + others
        "tokens": {"input": 1, "output": 1, "cache_creation": 0, "cache_read": 0},
        "success": True,
    }
    rr = await client.post("/record", json=bad_payload, headers=headers)
    assert rr.status_code == 400
