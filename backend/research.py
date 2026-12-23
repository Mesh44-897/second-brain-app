from collections.abc import Callable
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from ddgs import DDGS

from backend.db import DEFAULT_DB_PATH, get_connection, init_db

RESEARCH_DESTINATION = "DuckDuckGo Public Search (https://duckduckgo.com)"

RESEARCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS research_logs (
    id TEXT PRIMARY KEY,
    approval_id TEXT NOT NULL,
    query TEXT NOT NULL,
    destination TEXT NOT NULL,
    results_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
"""

RESEARCH_PATTERN = re.compile(
    r"<<<RESEARCH\s*(\{.*?\})\s*RESEARCH>>>",
    re.DOTALL,
)

SearchFn = Callable[[str, int], list[dict]]


class ResearchSearchError(RuntimeError):
    """Raised when an approved public search provider fails."""

def init_research_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.executescript(RESEARCH_SCHEMA_SQL)

def _research_hash(query: str, destination: str) -> str:
    raw = f"{destination}:{query.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()

def clean_search_query(raw_text: str) -> str:
    """Ensure a search query is single-line, trimmed, and bounded in length."""
    single_line = " ".join(raw_text.split())
    return single_line[:120]

def extract_research_from_reply(reply_text: str) -> tuple[str, str | None]:
    """Extract <<<RESEARCH {"query": "..."} RESEARCH>>> from an AI reply."""
    match = RESEARCH_PATTERN.search(reply_text)
    if not match:
        return reply_text.strip(), None

    cleaned_text = RESEARCH_PATTERN.sub("", reply_text).strip()
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return cleaned_text, None

    if not isinstance(data, dict) or "query" not in data:
        return cleaned_text, None

    query = clean_search_query(str(data["query"]))
    return cleaned_text, (query if query else None)

def fetch_duckduckgo_public(query: str, max_results: int = 5) -> list[dict]:
    """Fetch public web search results via DuckDuckGo without private context."""
    results: list[dict] = []
    with DDGS() as ddgs:
        for item in ddgs.text(query, region="uk-en", max_results=max_results):
            results.append(
                {
                    "title": str(item.get("title", "")).strip(),
                    "url": str(item.get("href", "")).strip(),
                    "snippet": str(item.get("body", "")).strip(),
                }
            )
    return results

def create_research_proposal(
    query: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Record a pending public research request in SQLite."""
    init_research_db(db_path)
    clean_query = clean_search_query(query)
    if not clean_query:
        raise ValueError("Research query cannot be empty.")

    approval_id = str(uuid.uuid4())
    payload_hash = _research_hash(clean_query, RESEARCH_DESTINATION)
    now_iso = datetime.now(timezone.utc).isoformat()
    data_sent = (
        "Only the exact public search query string and standard HTTPS "
        "connection metadata (no private files, notes, or chat history)."
    )

    spec = json.dumps(
        {
            "query": clean_query,
            "destination": RESEARCH_DESTINATION,
            "data_sent": data_sent,
        }
    )

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO approval_requests (
                id, action_type, target_path, payload_sha256, status, created_at
            )
            VALUES (?, 'public_research', ?, ?, 'pending', ?)
            """,
            (approval_id, spec, payload_hash, now_iso),
        )

    return {
        "id": approval_id,
        "action_type": "public_research",
        "query": clean_query,
        "destination": RESEARCH_DESTINATION,
        "data_sent": data_sent,
        "payload_sha256": payload_hash,
        "status": "pending",
        "created_at": now_iso,
    }

def list_pending_research(db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Return all pending public research requests awaiting human approval."""
    init_research_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, target_path, payload_sha256, status, created_at
            FROM approval_requests
            WHERE status = 'pending' AND action_type = 'public_research'
            ORDER BY created_at DESC
            """
        ).fetchall()

    items: list[dict] = []
    for row in rows:
        spec = json.loads(row["target_path"])
        items.append(
            {
                "id": row["id"],
                "action_type": "public_research",
                "query": spec["query"],
                "destination": spec["destination"],
                "data_sent": spec["data_sent"],
                "payload_sha256": row["payload_sha256"],
                "status": row["status"],
                "created_at": row["created_at"],
            }
        )
    return items

def decide_research_proposal(
    approval_id: str,
    approve: bool,
    db_path: Path = DEFAULT_DB_PATH,
    search_fn: SearchFn = fetch_duckduckgo_public,
) -> dict:
    """Approve (and execute once) or cancel a pending public research request."""
    init_research_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, action_type, target_path, payload_sha256, status
            FROM approval_requests
            WHERE id = ? AND action_type = 'public_research'
            """,
            (approval_id,),
        ).fetchone()

        if not row:
            raise FileNotFoundError(f"Research approval request not found: {approval_id}")

        if row["status"] != "pending":
            raise RuntimeError(
                f"Research request cannot be modified or replayed (status: {row['status']})."
            )

        if not approve:
            conn.execute(
                """
                UPDATE approval_requests
                SET status = 'rejected', decided_at = ?
                WHERE id = ?
                """,
                (now_iso, approval_id),
            )
            return {"id": approval_id, "status": "rejected"}

        spec = json.loads(row["target_path"])
        expected_hash = _research_hash(spec["query"], spec["destination"])
        if expected_hash != row["payload_sha256"]:
            raise ValueError("Research query SHA-256 mismatch; refusing to send.")

        try:
            results = search_fn(spec["query"], 5)
        except Exception as exc:
            raise ResearchSearchError(
                f"Public search failed for approved query: {exc}"
            ) from exc
        log_id = str(uuid.uuid4())

        conn.execute(
            """
            INSERT INTO research_logs (
                id, approval_id, query, destination, results_json, fetched_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                log_id,
                approval_id,
                spec["query"],
                spec["destination"],
                json.dumps(results),
                now_iso,
            ),
        )
        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'executed', decided_at = ?, executed_at = ?
            WHERE id = ?
            """,
            (now_iso, now_iso, approval_id),
        )

    return {
        "id": approval_id,
        "status": "executed",
        "query": spec["query"],
        "destination": spec["destination"],
        "results": results,
    }
