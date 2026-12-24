"""Deterministic chat scope routing for Projects vs Apple Notes."""

from __future__ import annotations

import re

VALID_SCOPES = ("projects", "notes", "both")

_BOTH_PATTERNS = [
    re.compile(
        r"\b(?:in|from|across|search|check|look\s+in)\s+(?:both\s+)?(?:my\s+|the\s+)?"
        r"(?:apple\s+)?notes?\b.*\b(?:and|plus|&)\s+(?:my\s+|the\s+)?(?:projects?|project\s+files?|files?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:in|from|across|search|check|look\s+in)\s+(?:both\s+)?(?:my\s+|the\s+)?"
        r"(?:projects?|project\s+files?|files?)\b.*\b(?:and|plus|&)\s+(?:my\s+|the\s+)?(?:apple\s+)?notes?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bboth\s+(?:my\s+)?(?:apple\s+)?notes?\s+and\s+(?:my\s+)?(?:projects?|files?)\b", re.IGNORECASE),
    re.compile(r"\b(?:notes?|apple\s+notes)\s+(?:and|plus|\+)\s+(?:projects?|project\s+files?)\b", re.IGNORECASE),
]

_NOTES_PATTERNS = [
    re.compile(r"\bapple\s+notes\b", re.IGNORECASE),
    re.compile(r"\bnotes\s+app\b", re.IGNORECASE),
    re.compile(
        r"\b(?:in|from|inside|check|search|look\s+in|look\s+at|find\s+in|read|open)\s+"
        r"(?:my\s+|the\s+)?notes?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bmy\s+notes?\b", re.IGNORECASE),
    re.compile(r"\bnote\s+titled\b", re.IGNORECASE),
    re.compile(r"\bin\s+a\s+note\b", re.IGNORECASE),
]


def normalize_scope(scope: str | None) -> str:
    if scope is None:
        return "projects"
    cleaned = str(scope).strip().lower()
    if cleaned not in VALID_SCOPES:
        raise ValueError("Scope must be one of: projects, notes, both.")
    return cleaned


def message_mentions_notes(message: str) -> bool:
    return any(pattern.search(message or "") for pattern in _NOTES_PATTERNS)


def message_mentions_both(message: str) -> bool:
    return any(pattern.search(message or "") for pattern in _BOTH_PATTERNS)


def resolve_chat_scope(message: str, requested_scope: str | None = None) -> str:
    """Resolve effective scope: deterministic phrase routing plus UI selector.

    An explicit ``notes`` or ``both`` selector always wins. Otherwise a
    deterministic phrase such as "in my notes" or "Apple Notes" switches the
    turn to Notes, even when the selector is at its default Projects value.
    """
    scope = normalize_scope(requested_scope)
    if scope == "both":
        return "both"
    if scope == "notes":
        return "notes"
    if message_mentions_both(message):
        return "both"
    if message_mentions_notes(message):
        return "notes"
    return "projects"
