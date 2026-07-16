"""Day 3 tests: BYOK endpoints, rate limiting, audit log."""

from __future__ import annotations

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from agensflow_mcp.app import create_app
from agensflow_mcp.auth.rate_limit import _reset_for_tests, _TIER_LIMITS
from agensflow_mcp.db.models import AuditEvent, Base
from agensflow_mcp.db.session import get_engine, get_session_factory, init_db


@pytest_asyncio.fixture(autouse=True)
async def _fresh_state():
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    _reset_for_tests()
    yield


@pytest_asyncio.fixture
async def client():
    app = create_app()
    await init_db()
    transport = ASGITransport(app=app)
    async with LifespanManager(app):
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def _key(client: AsyncClient) -> str:
    resp = await client.post("/auth/anonymous")
    return resp.json()["api_key"]


@pytest.mark.asyncio
async def test_byok_register_get_remove_cycle(client: AsyncClient) -> None:
    key = await _key(client)
    headers = {"Authorization": f"Bearer {key}"}

    # Status before register: not registered.
    r = await client.get("/auth/byok", headers=headers)
    assert r.status_code == 200
    assert r.json()["registered"] is False

    # Register.
    r = await client.post(
        "/auth/byok",
        headers=headers,
        json={"openrouter_key": "sk-or-test-fake-1234567890", "model": "anthropic/claude-haiku-4.5"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "registered"

    # Status after register: registered.
    r = await client.get("/auth/byok", headers=headers)
    assert r.json()["registered"] is True

    # Reject malformed keys.
    r = await client.post(
        "/auth/byok",
        headers=headers,
        json={"openrouter_key": "not-a-real-key"},
    )
    assert r.status_code == 400

    # Remove.
    r = await client.delete("/auth/byok", headers=headers)
    assert r.status_code == 200
    r = await client.get("/auth/byok", headers=headers)
    assert r.json()["registered"] is False


@pytest.mark.asyncio
async def test_rate_limit_429(client: AsyncClient, monkeypatch) -> None:
    # Tighten free limit so we don't have to spam 5000 calls.
    monkeypatch.setitem(_TIER_LIMITS, "free", (3, 86400))
    _reset_for_tests()

    key = await _key(client)
    headers = {"Authorization": f"Bearer {key}"}
    payload = {
        "session_id": "rl",
        "tool_name": "Agent",
        "tool_input": {"description": "x", "prompt": "y", "subagent_type": "general-purpose"},
        "effort": {"level": "high"},
        "tool_use_id": "toolu_rl",
    }

    ok = 0
    for _ in range(3):
        r = await client.post("/route", json=payload, headers=headers)
        if r.status_code == 200:
            ok += 1
    assert ok == 3

    # 4th should 429.
    r = await client.post("/route", json=payload, headers=headers)
    assert r.status_code == 429
    assert "Retry-After" in r.headers


@pytest.mark.asyncio
async def test_audit_log_records_key_issuance_and_byok(client: AsyncClient) -> None:
    # /auth/anonymous → expect api_key.issued audit row
    auth_resp = await client.post("/auth/anonymous")
    api_key = auth_resp.json()["api_key"]
    headers = {"Authorization": f"Bearer {api_key}"}

    # /auth/byok → expect byok.registered audit row
    await client.post(
        "/auth/byok",
        headers=headers,
        json={"openrouter_key": "sk-or-test-abc"},
    )

    factory = get_session_factory()
    async with factory() as session:
        events = (await session.execute(select(AuditEvent))).scalars().all()
        kinds = {e.kind for e in events}

    assert "api_key.issued" in kinds
    assert "byok.registered" in kinds
