"""Synthetic tests for the synthetic app. Not real."""

from sandbox.app import handle_health, handle_echo


def test_health():
    assert handle_health()["status"] == "ok"


def test_echo():
    assert handle_echo({"a": 1}) == {"echo": {"a": 1}}
