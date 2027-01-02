"""Deterministic chat scope routing and note proposal parsing."""

from __future__ import annotations

import json
import re

VALID_SCOPES = ("projects", "notes", "both")
NOTE_PROPOSAL_PATTERN = re.compile(
    r"<<<NOTE_PROPOSAL\b(.*?)NOTE_PROPOSAL>>>",
    re.DOTALL,
)

_BOTH_PATTERNS = [
    re.compile(
        r"\b(?:in|from|across|search|check|look\s+in)\s+(?:both\s+)?(?:my\s+|the\s+)?"
        r"(?:(?:apple|mac|macos)\s+)?notes?\b.*\b(?:and|plus|&)\s+(?:my\s+|the\s+)?(?:projects?|project\s+files?|files?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:in|from|across|search|check|look\s+in)\s+(?:both\s+)?(?:my\s+|the\s+)?"
        r"(?:projects?|project\s+files?|files?)\b.*\b(?:and|plus|&)\s+(?:my\s+|the\s+)?(?:(?:apple|mac|macos)\s+)?notes?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bboth\s+(?:my\s+)?(?:(?:apple|mac|macos)\s+)?notes?\s+and\s+(?:my\s+)?(?:projects?|files?)\b", re.IGNORECASE),
    re.compile(r"\b(?:notes?|(?:apple|mac|macos)\s+notes)\s+(?:and|plus|\+)\s+(?:projects?|project\s+files?)\b", re.IGNORECASE),
]

_NOTES_PATTERNS = [
    re.compile(r"\b(?:apple|mac|macos|icloud)\s+notes?\b", re.IGNORECASE),
    re.compile(r"\bnotes?\s+app\b", re.IGNORECASE),
    re.compile(
        r"\b(?:in|from|inside|check|search|look\s+in|look\s+at|find\s+in|read|open)\s+"
        r"(?:my\s+|the\s+)?notes?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bmy\s+notes?\b", re.IGNORECASE),
    re.compile(r"\bnote\s+titled\b", re.IGNORECASE),
    re.compile(r"\bin\s+a\s+note\b", re.IGNORECASE),
    re.compile(
        r"\b(?:to|into|under)\s+(?:my\s+|the\s+)?notes?\b",
        re.IGNORECASE,
    ),
]

_PROJECT_CONTEXT_PATTERN = re.compile(
    r"\bprojects?/[A-Za-z0-9._/-]+|\b(?:this|the|active)\s+project\b|\bproject\s+files?\b",
    re.IGNORECASE,
)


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
        if _PROJECT_CONTEXT_PATTERN.search(message or ""):
            return "both"
        return "notes"
    return "projects"


def _normalize_proposal_content(value: object) -> str:
    return (
        str(value)
        .replace("\\r\\n", "\n")
        .replace("\\\\n", "\n")
        .replace("\\n", "\n")
    )


def extract_note_proposal_from_reply(reply_text: str) -> tuple[str, dict | None]:
    """Extract a structured Apple Notes create proposal from an AI reply.

    The model supplies a folder name/path plus optional account; the server
    resolves that against the synced Notes mirror before queueing an approval.
    """
    match = NOTE_PROPOSAL_PATTERN.search(reply_text or "")
    if not match:
        return (reply_text or "").strip(), None

    cleaned_text = NOTE_PROPOSAL_PATTERN.sub("", reply_text).strip()
    try:
        data = json.loads(match.group(1), strict=False)
    except (TypeError, json.JSONDecodeError):
        return cleaned_text, None
    if not isinstance(data, dict):
        return cleaned_text, None

    folder = str(data.get("folder") or data.get("folder_path") or "").strip()
    folder_id = str(data.get("folder_id") or "").strip()
    account = str(data.get("account") or "").strip()
    title = str(data.get("title") or "").strip()
    content = _normalize_proposal_content(data.get("content") or "")
    if not (folder or folder_id) or not title or not content.strip():
        return cleaned_text, None

    return cleaned_text, {
        "account": account,
        "folder": folder,
        "folder_id": folder_id,
        "title": title,
        "content": content,
    }
