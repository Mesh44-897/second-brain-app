"""Deterministic chat scope routing and note proposal parsing."""

from __future__ import annotations

import json
import re

VALID_SCOPES = ("projects", "notes", "both")
NOTE_PROPOSAL_PATTERN = re.compile(
    r"<<<NOTE_PROPOSAL\b(.*?)NOTE_PROPOSAL>{1,3}",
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


_PROJECT_REFERENCE_PATTERN = re.compile(r"\bprojects/([A-Za-z0-9._/-]+)", re.IGNORECASE)


def referenced_project_from_message(
    message: str,
    known_paths: list[str] | None = None,
) -> str | None:
    """Return the single project path referenced as projects/<path> in a message."""
    candidates: list[str] = []
    known = [str(path).strip("/") for path in (known_paths or []) if str(path).strip("/")]
    for match in _PROJECT_REFERENCE_PATTERN.finditer(message or ""):
        raw = match.group(1).strip().strip(".,;:)]}\"'").rstrip("/")
        if not raw:
            continue
        if known:
            matched = next(
                (
                    path
                    for path in known
                    if raw.casefold() == path.casefold()
                    or raw.casefold().startswith(path.casefold() + "/")
                ),
                None,
            )
            if matched is None:
                continue
            raw = matched
        if raw not in candidates:
            candidates.append(raw)
    return candidates[0] if len(candidates) == 1 else None


def note_content_looks_like_project_placeholder(
    content: str,
    *,
    title: str,
    project_rel_path: str,
) -> bool:
    """Detect thin project-reference bodies such as a title or path alone."""
    text = str(content or "").strip()
    if not text:
        return True
    compact = re.sub(r"\s+", " ", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(compact) >= 200 and len(lines) >= 2:
        return False
    lowered = compact.casefold()
    rel = str(project_rel_path or "").strip("/").casefold()
    title_folded = str(title or "").strip().casefold()
    mentions_project = bool(rel) and (
        f"projects/{rel}" in lowered or rel in lowered
    )
    mentions_title = bool(title_folded) and title_folded in lowered
    residual = lowered
    if rel:
        residual = residual.replace(f"projects/{rel}", " ").replace(rel, " ")
    if title_folded:
        residual = residual.replace(title_folded, " ")
    residual_alnum = re.sub(r"[^a-z0-9]+", "", residual)
    if len(compact) < 80 and (
        mentions_project
        or mentions_title
        or " in notes" in lowered
        or lowered.startswith(("add ", "save "))
    ):
        return True
    if len(lines) == 1 and (mentions_project or mentions_title) and len(residual_alnum) <= 40:
        return True
    if (
        len(compact) < 200
        and (mentions_project or mentions_title)
        and len(residual_alnum) <= 20
    ):
        return True
    return False


def build_project_note_content(
    project_rel_path: str,
    title: str,
    retrieved_chunks: list[dict] | None,
) -> str:
    """Build a deterministic note body from retrieved project chunks."""
    rel = str(project_rel_path or "").strip("/")
    sections: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for chunk in retrieved_chunks or []:
        chunk_project = str(chunk.get("project_rel_path") or "").strip("/")
        if chunk_project != rel:
            continue
        file_rel = str(chunk.get("file_rel_path") or "").strip()
        text = str(chunk.get("content") or "").strip()
        if not text:
            continue
        key = (file_rel, text)
        if key in seen:
            continue
        seen.add(key)
        sections.append((file_rel, text))
    if not sections:
        return ""
    lines: list[str] = []
    if str(title or "").strip():
        lines.append(f"Project: {str(title).strip()}")
    lines.append(f"Path: projects/{rel}/")
    for file_rel, text in sections:
        lines.append("")
        lines.append(file_rel or "Project notes")
        lines.append(text)
    return "\n".join(lines).strip()
