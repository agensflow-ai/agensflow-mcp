"""Extension protocol — register_* hooks + plugin discovery.

Covers:
  * Direct registration via `register_reward_extension` / `register_router` /
    `register_models`
  * `load_installed_plugins()` no-op when no entry points are declared
  * Snapshot semantics of `reward_extensions()` / `router_extensions()` /
    `model_extensions()`
  * Reset helper for test isolation

We deliberately don't test the actual entry-point discovery here — that requires an
installed distribution declaring the group. `tests/integration/` covers the wired
enterprise-overlay scenario when the overlay package is installed alongside.
"""

from __future__ import annotations

import pytest
from fastapi import APIRouter

from agensflow_mcp.extensions import (
    _reset_for_tests,
    load_installed_plugins,
    model_extensions,
    register_models,
    register_reward_extension,
    register_router,
    reward_extensions,
    router_extensions,
)


@pytest.fixture(autouse=True)
def _reset() -> None:
    _reset_for_tests()
    yield
    _reset_for_tests()


def test_reward_registry_starts_empty() -> None:
    assert reward_extensions() == []
    assert router_extensions() == []
    assert model_extensions() == []


def test_register_reward_extension_appends() -> None:
    def one(inputs) -> float:
        return 0.1

    def two(inputs) -> float:
        return 0.2

    register_reward_extension(one)
    register_reward_extension(two)
    assert reward_extensions() == [one, two]


def test_register_router_appends() -> None:
    r1 = APIRouter(prefix="/foo")
    r2 = APIRouter(prefix="/bar")
    register_router(r1)
    register_router(r2)
    assert router_extensions() == [r1, r2]


def test_register_models_appends() -> None:
    called: list[str] = []

    def reg(base) -> None:
        called.append("reg_called")

    register_models(reg)
    exts = model_extensions()
    assert len(exts) == 1
    # Invoking the registered fn does what it should
    exts[0](object)
    assert called == ["reg_called"]


def test_snapshots_do_not_leak_mutations() -> None:
    """`reward_extensions()` etc. return a COPY so callers can't accidentally
    corrupt the registry."""
    def dummy(inputs) -> float:
        return 0.0

    register_reward_extension(dummy)
    snap = reward_extensions()
    snap.append(lambda i: 999.0)
    assert reward_extensions() == [dummy]  # registry unchanged


def test_load_installed_plugins_noop_when_no_entry_points() -> None:
    """With no overlay installed, this must be silently harmless."""
    load_installed_plugins()
    assert reward_extensions() == []
    assert router_extensions() == []
    assert model_extensions() == []


def test_load_installed_plugins_survives_broken_plugin(monkeypatch) -> None:
    """A plugin that raises during register() must NOT crash boot — it should be
    logged and skipped so the free-tier server always starts."""
    from importlib import metadata

    class _FakeEP:
        name = "broken"
        value = "not.a.real.module"

        def load(self):
            raise RuntimeError("simulated plugin load failure")

    def fake_entry_points(*, group=None):
        return [_FakeEP()] if group == "agensflow_mcp.plugins" else []

    monkeypatch.setattr(metadata, "entry_points", fake_entry_points)
    # If load_installed_plugins re-raises, this line fails.
    load_installed_plugins()
    assert reward_extensions() == []


def test_load_installed_plugins_calls_register(monkeypatch) -> None:
    from importlib import metadata

    called: list[str] = []

    class _MockPlugin:
        @staticmethod
        def register() -> None:
            called.append("register")

            def penalty(inputs) -> float:
                return 0.42

            register_reward_extension(penalty)

    class _FakeEP:
        name = "mock_overlay"
        value = "mock.plugin.module"

        def load(self):
            return _MockPlugin

    def fake_entry_points(*, group=None):
        return [_FakeEP()] if group == "agensflow_mcp.plugins" else []

    monkeypatch.setattr(metadata, "entry_points", fake_entry_points)
    load_installed_plugins()
    assert called == ["register"]
    assert len(reward_extensions()) == 1
