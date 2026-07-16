"""FastAPI + FastMCP composition.

Two surfaces, one process, one engine:
  * FastAPI mounted at /        — plain-HTTP for hooks + dashboard
  * FastMCP  mounted at /mcp    — for direct MCP clients (advisory tools)

Both consume the shared engine module.

FastMCP 3.x note: use `http_app()` (not the removed `sse_app()`) and
chain its lifespan into FastAPI's so the session manager initialises
correctly before requests arrive.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse as StarletteJSONResponse

from agensflow_mcp.auth.middleware import CurrentUser, _resolve_user, _strip_bearer
from agensflow_mcp.config import get_settings
from agensflow_mcp.db.session import get_session_factory, init_db
from agensflow_mcp.extensions import load_installed_plugins, router_extensions
from agensflow_mcp.http_routes import auth, byok, judge, langgraph, outcomes, policy, routing
from agensflow_mcp.mcp_tools import mcp

log = structlog.get_logger()

# Build the FastMCP ASGI app once at module load so we can chain its
# lifespan into FastAPI's. path="/" so the streamable-http transport
# lives at the root of this sub-app; mounted at /mcp in FastAPI, the
# external endpoint is /mcp (not /mcp/mcp).
mcp_app = mcp.http_app(path="/")


class MCPBearerAuthMiddleware(BaseHTTPMiddleware):
    """Enforce Authorization: Bearer agf_... on every /mcp request.

    Stashes the resolved CurrentUser on request.state.current_user so
    MCP tools can pull user_id without re-doing the lookup.

    Unlike the HTTP /route + /record path, the /mcp surface does NOT
    auto-issue an anonymous key on missing/invalid auth — MCP clients
    are connected; they have a key. Return 401 instead.
    """

    async def dispatch(self, request: StarletteRequest, call_next):
        presented = _strip_bearer(request.headers.get("authorization"))
        if not presented:
            return StarletteJSONResponse(
                {"error": "missing Authorization: Bearer header"},
                status_code=401,
            )

        factory = get_session_factory()
        async with factory() as session:
            user = await _resolve_user(session, presented)

        if user is None:
            return StarletteJSONResponse(
                {"error": "invalid api key"},
                status_code=401,
            )

        request.state.current_user = CurrentUser(
            user_id=user.id,
            scope=user.scope,
            is_pro=user.is_pro,
            is_enterprise=user.is_enterprise,
        )
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    log.info("startup", env=settings.env, db=settings.database_url)
    # Nest FastMCP's lifespan inside ours so its session manager is live
    # before we accept requests.
    async with mcp_app.lifespan(app):
        await init_db()
        yield
    log.info("shutdown")


def create_app() -> FastAPI:
    # Discover overlay plugins BEFORE anything imports the reward pipeline or the
    # SQLAlchemy Base — that way an installed overlay's models get registered on the
    # shared metadata in time for init_db()'s create_all() sweep, and its reward
    # extensions are visible on the first `compute_reward` call.
    load_installed_plugins()

    settings = get_settings()

    # Production safety: refuse to boot with the default JWT secret.
    # JWT_SECRET also derives the Fernet key used to encrypt BYOK keys
    # at rest, so the shipped default would expose every user's OR key.
    if settings.env == "production" and settings.jwt_secret == "change_this_in_production":
        raise RuntimeError(
            "AGF_JWT_SECRET must be set to a non-default value in production. "
            "BYOK key encryption derives from this secret; shipping the default "
            "would leak every user's OpenRouter key."
        )

    app = FastAPI(
        title="AgensFlow MCP",
        version="0.1.0",
        description=(
            "Learned coordination substrate for coding-agent loops. "
            "Plain-HTTP at /; MCP at /mcp."
        ),
        lifespan=lifespan,
    )

    origins = (
        ["*"]
        if settings.cors_origins.strip() == "*"
        else [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-AgensFlow-Api-Key"],
    )

    # Plain-HTTP surface (what the verified hook integration uses).
    app.include_router(routing.router)
    app.include_router(outcomes.router)
    app.include_router(policy.router)
    app.include_router(auth.router)
    app.include_router(byok.router)
    app.include_router(judge.router)
    app.include_router(langgraph.router)

    # Overlay-registered routers (empty list when no overlay is installed).
    for extension_router in router_extensions():
        app.include_router(extension_router)

    # MCP surface — bearer-auth-wrapped FastMCP Starlette app under /mcp.
    mcp_app.add_middleware(MCPBearerAuthMiddleware)
    app.mount("/mcp", mcp_app)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
