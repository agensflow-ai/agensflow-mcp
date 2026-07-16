"""Extension protocol — the narrow hook API a private overlay uses to register itself.

Public `agensflow-mcp` runs as a self-contained free-tier server by default. If a
private overlay (e.g. `agensflow-mcp-enterprise`) is installed alongside, it declares
an entry point in group `agensflow_mcp.plugins` pointing at a module whose `register()`
function calls the three `register_*` hooks below. At app boot, `load_installed_plugins()`
discovers those entry points and invokes each `register()` exactly once.

The hook surface is deliberately narrow — three registries, one loader — so the public
package can be published without ANY private-tier vocabulary reachable
from `src/agensflow_mcp/`. When no overlay is installed, all three registries stay empty
and the server runs unchanged.

Contract:
  * `register_reward_extension(fn)` — `fn(inputs: RewardInputs) -> float` returns a
    scalar penalty (subtracted from the base reward). Called once per reward
    computation, in order of registration.
  * `register_router(r)` — extra FastAPI router mounted after the public routers.
    Endpoint paths are the overlay's responsibility.
  * `register_models(fn)` — `fn(base: type[DeclarativeBase]) -> None` receives the
    shared SQLAlchemy Base at load time so the overlay can define companion tables on
    the same metadata.
"""

from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable

import structlog
from fastapi import APIRouter

log = structlog.get_logger()


@runtime_checkable
class _RewardExtensionFn(Protocol):
    def __call__(self, inputs: Any) -> float:
        """Return a scalar penalty. `inputs` is the public `RewardInputs` dataclass."""
        ...


_REWARD_EXTENSIONS: list[_RewardExtensionFn] = []
_ROUTER_EXTENSIONS: list[APIRouter] = []
_MODEL_EXTENSIONS: list[Callable[[type], None]] = []


def register_reward_extension(fn: _RewardExtensionFn) -> None:
    """Add a reward-penalty function. Called once per compute_reward call."""
    _REWARD_EXTENSIONS.append(fn)


def register_router(router: APIRouter) -> None:
    """Add a FastAPI router to be mounted after the public routers."""
    _ROUTER_EXTENSIONS.append(router)


def register_models(fn: Callable[[type], None]) -> None:
    """Register a callback that defines SQLAlchemy models on the shared Base."""
    _MODEL_EXTENSIONS.append(fn)


def reward_extensions() -> list[_RewardExtensionFn]:
    """Snapshot of currently-registered reward extensions (used by engine.reward)."""
    return list(_REWARD_EXTENSIONS)


def router_extensions() -> list[APIRouter]:
    return list(_ROUTER_EXTENSIONS)


def model_extensions() -> list[Callable[[type], None]]:
    return list(_MODEL_EXTENSIONS)


def load_installed_plugins() -> None:
    """Discover and load overlay plugins from `agensflow_mcp.plugins` entry points.

    Called once from `create_app()` before route mounts. If no overlay is installed the
    discovery returns an empty iterable and this function is a no-op — the public
    server then runs as free-tier by construction, with no overlay code reachable.
    """
    try:
        from importlib.metadata import entry_points
    except ImportError:  # pragma: no cover — 3.11+ has it
        log.warning("extensions.load_installed_plugins: importlib.metadata missing")
        return

    try:
        eps = entry_points(group="agensflow_mcp.plugins")
    except TypeError:
        # Python 3.9 compat shim — entry_points() didn't accept group kwarg
        # We don't support 3.9 (project requires 3.11+) but keep the guard just in case.
        eps = entry_points().get("agensflow_mcp.plugins", [])  # type: ignore[union-attr]

    for ep in eps:
        try:
            plugin = ep.load()
            register_fn = getattr(plugin, "register", None)
            if register_fn is None:
                log.warning(
                    "extensions.plugin_missing_register",
                    plugin=ep.name,
                    module=ep.value,
                )
                continue
            register_fn()
            log.info("extensions.plugin_loaded", plugin=ep.name, module=ep.value)
        except Exception as exc:  # noqa: BLE001 — never crash boot on a bad plugin
            log.exception(
                "extensions.plugin_load_failed",
                plugin=ep.name,
                module=ep.value,
                error=repr(exc),
            )


def _reset_for_tests() -> None:
    """Test-only helper — clears all registries. Not for production use."""
    _REWARD_EXTENSIONS.clear()
    _ROUTER_EXTENSIONS.clear()
    _MODEL_EXTENSIONS.clear()
