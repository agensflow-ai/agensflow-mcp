"""Pytest config — defaults to in-memory SQLite."""

from __future__ import annotations

import os

# Override DB to use in-memory SQLite for tests, before any imports.
os.environ.setdefault("AGF_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("AGF_ENV", "test")
