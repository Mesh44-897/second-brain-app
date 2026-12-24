import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.db import DEFAULT_DB_PATH, get_connection, init_db

def create_conversation(
    title: str = "New Conversation",
    project_id: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Create and persist a new conversation record in SQLite."""
    init_db(db_path)
    conv_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_title = title.strip() or "New Conversation"

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, project_id, title, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (conv_id, project_id, clean_title, now_iso, now_iso),
        )

    return {
        "id": conv_id,
        "project_id": project_id,
        "title": clean_title,
        "created_at": now_iso,
        "updated_at": now_iso,
    }

def list_conversations(
    project_id: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    """List saved conversations ordered by most recently updated."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        if project_id:
            rows = conn.execute(
                """
                SELECT id, project_id, title, created_at, updated_at
                FROM conversations
                WHERE project_id = ?
                ORDER BY updated_at DESC
                """,
                (project_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, project_id, title, created_at, updated_at
                FROM conversations
                ORDER BY updated_at DESC
                """
            ).fetchall()

    return [dict(row) for row in rows]

def add_message(
    conversation_id: str,
    role: str,
    content: str,
    model: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    attachments: list[dict] | None = None,
    used_notes: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Save a single chat message and update the parent conversation timestamp."""
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_attachments = list(attachments or [])

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO messages (
                conversation_id, role, content, model,
                input_tokens, output_tokens, attachments_json,
                used_notes, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                role,
                content,
                model,
                input_tokens,
                output_tokens,
                json.dumps(clean_attachments, sort_keys=True),
                1 if used_notes else 0,
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now_iso, conversation_id),
        )
        msg_id = cursor.lastrowid

    return {
        "id": msg_id,
        "conversation_id": conversation_id,
        "role": role,
        "content": content,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "attachments": clean_attachments,
        "used_notes": bool(used_notes),
        "created_at": now_iso,
    }

def get_conversation_messages(
    conversation_id: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    """Return all saved messages for a conversation in chronological order."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, conversation_id, role, content, model,
                   input_tokens, output_tokens, attachments_json,
                   used_notes, created_at
            FROM messages
            WHERE conversation_id = ?
            ORDER BY id ASC
            """,
            (conversation_id,),
        ).fetchall()

    messages: list[dict] = []
    for row in rows:
        item = dict(row)
        raw_attachments = item.pop("attachments_json", "[]")
        try:
            parsed = json.loads(raw_attachments or "[]")
        except (TypeError, json.JSONDecodeError):
            parsed = []
        item["attachments"] = parsed if isinstance(parsed, list) else []
        messages.append(item)
    return messages
