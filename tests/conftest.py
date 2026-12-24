"""Shared test guards.

Unit/API tests must never start the real Apple Notes MCP server, talk to
Notes.app, or trigger background sync. Individual Notes tests use the fake
MCP server explicitly and set SB_NOTES_ENABLED themselves.
"""

from __future__ import annotations

import pytest

from backend.notes_mcp import reset_notes_client


@pytest.fixture(autouse=True)
def _disable_live_apple_notes(monkeypatch):
    monkeypatch.setenv("SB_NOTES_ENABLED", "0")
    yield
    reset_notes_client()
