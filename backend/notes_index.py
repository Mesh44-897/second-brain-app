"""Local Apple Notes mirror: SQLite metadata, FTS5 chunks, and Qdrant vectors.

Notes.app remains the source of truth. This module only stores mirrored text
and metadata under second-brain-data/ (which existing backups already include).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import uuid

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from backend.db import DEFAULT_DB_PATH, get_connection, init_db
from backend.keyword_index import _build_safe_fts_query, chunk_text
from backend.notes_text import excerpt, html_to_text, note_body_text
from backend.vector_index import (
    DEFAULT_QDRANT_PATH,
    EmbedFn,
    embed_texts_ollama,
)

NOTES_COLLECTION_NAME = "second_brain_notes"
EXCLUDED_FOLDERS = {"recently deleted", "second brain trash"}


def normalize_folders(
    folders: list[dict] | None,
    accounts: list[dict] | None = None,
) -> list[dict]:
    """Attach parent IDs, canonical paths, and depths to flat folder records.

    Accepts legacy flat exports without a parent_id and treats them as direct
    children of their account. Never trusts folder names for identity.
    """
    raw_folders = [dict(item) for item in (folders or []) if isinstance(item, dict)]
    account_id_by_name: dict[str, str] = {}
    for account in accounts or []:
        if not isinstance(account, dict):
            continue
        name = str(account.get("name") or "")
        acct_id = str(account.get("id") or "")
        if name:
            account_id_by_name[name] = acct_id
    keyed: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for index, folder in enumerate(raw_folders):
        account = str(folder.get("account") or "")
        account_id = str(folder.get("account_id") or account_id_by_name.get(account) or "")
        folder_id = str(folder.get("folder_id") or folder.get("id") or "")
        if not folder_id:
            folder_id = f"__folder_{account_id}_{index}"
        account_key = account_id or account
        key = (account_key, folder_id)
        if key in keyed:
            continue
        name = str(folder.get("name") or folder.get("folder") or "")
        parent_id = str(folder.get("parent_id") or account_id or account_key)
        item = {
            **folder,
            "account": account,
            "account_id": account_id,
            "name": name,
            "folder": name,
            "id": folder_id,
            "folder_id": folder_id,
            "parent_id": parent_id,
        }
        try:
            item["note_count"] = int(item.get("note_count") or 0)
        except (TypeError, ValueError):
            item["note_count"] = 0
        keyed[key] = item
        order.append(key)

    # Determine each folder's parent folder (or account root) defensively.
    parent_folder: dict[tuple[str, str], tuple[str, str] | None] = {}
    for key, item in keyed.items():
        acct_key = key[0]
        parent_id = item["parent_id"]
        parent_key: tuple[str, str] | None = None
        if parent_id and parent_id != item.get("account_id") and parent_id != acct_key:
            candidate = (acct_key, parent_id)
            if candidate in keyed and candidate != key:
                parent_key = candidate
        parent_folder[key] = parent_key

    paths: dict[tuple[str, str], tuple[str, int]] = {}

    def resolve_path(key: tuple[str, str], seen: set[tuple[str, str]]) -> tuple[str, int]:
        if key in paths:
            return paths[key]
        item = keyed[key]
        parent_key = parent_folder.get(key)
        if parent_key is None or parent_key in seen:
            result = (f"/{item['name']}", 0)
            paths[key] = result
            return result
        seen.add(key)
        parent_path, parent_depth = resolve_path(parent_key, seen)
        seen.discard(key)
        result = (f"{parent_path}/{item['name']}", parent_depth + 1)
        paths[key] = result
        return result

    normalized: list[dict] = []
    for key in order:
        item = keyed[key]
        path, depth = resolve_path(key, set())
        parent_key = parent_folder.get(key)
        if parent_key is None:
            item["parent_id"] = item.get("account_id") or key[0]
        else:
            item["parent_id"] = keyed[parent_key]["id"]
        item["path"] = path
        item["depth"] = depth
        normalized.append(item)
    return normalized


def build_folder_tree(
    folders: list[dict] | None,
    accounts: list[dict] | None = None,
) -> list[dict]:
    """Build nested account/folder tree from normalized or flat folder records."""
    normalized = normalize_folders(folders, accounts)
    account_order: list[tuple[str, str]] = []
    nodes_by_account: dict[str, dict] = {}
    for account in accounts or []:
        if not isinstance(account, dict):
            continue
        name = str(account.get("name") or "")
        acct_id = str(account.get("id") or "")
        key = acct_id or name
        if key in nodes_by_account:
            continue
        node = {
            "type": "account",
            "id": acct_id,
            "account": name,
            "name": name,
            "account_id": acct_id,
            "path": "",
            "note_count": 0,
            "children": [],
        }
        nodes_by_account[key] = node
        account_order.append((key, acct_id))
    for folder in normalized:
        acct_key = folder.get("account_id") or str(folder.get("account") or "")
        if acct_key not in nodes_by_account:
            name = str(folder.get("account") or "")
            node = {
                "type": "account",
                "id": acct_key,
                "account": name,
                "name": name,
                "account_id": acct_key,
                "path": "",
                "note_count": 0,
                "children": [],
            }
            nodes_by_account[acct_key] = node
            account_order.append((acct_key, acct_key))

    folder_nodes: dict[tuple[str, str], dict] = {}
    for folder in normalized:
        acct_key = folder.get("account_id") or str(folder.get("account") or "")
        node = {
            "type": "folder",
            "id": folder["id"],
            "name": folder["name"],
            "account": folder.get("account") or "",
            "account_id": folder.get("account_id") or "",
            "parent_id": folder.get("parent_id") or "",
            "path": folder["path"],
            "depth": folder["depth"],
            "note_count": folder["note_count"],
            "children": [],
        }
        folder_nodes[(acct_key, folder["id"])] = node
        nodes_by_account[acct_key]["note_count"] += folder["note_count"]

    for folder in normalized:
        acct_key = folder.get("account_id") or str(folder.get("account") or "")
        node = folder_nodes[(acct_key, folder["id"])]
        parent_id = folder.get("parent_id") or ""
        parent_node = folder_nodes.get((acct_key, parent_id))
        if parent_node is not None and parent_node is not node:
            parent_node["children"].append(node)
        else:
            nodes_by_account[acct_key]["children"].append(node)

    return [nodes_by_account[key] for key, _acct_id in account_order]

NOTES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL,
    folder_id TEXT NOT NULL DEFAULT '',
    folder_path TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    modified_at TEXT NOT NULL DEFAULT '',
    source_hash TEXT NOT NULL DEFAULT '',
    has_attachments INTEGER NOT NULL DEFAULT 0,
    attachment_count INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0,
    indexed_at TEXT NOT NULL DEFAULT '',
    attachment_text_modified_at TEXT NOT NULL DEFAULT ''
);

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    note_id UNINDEXED,
    chunk_index UNINDEXED,
    content
);

CREATE TABLE IF NOT EXISTS notes_sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_sync_at TEXT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    accounts_json TEXT NOT NULL DEFAULT '[]',
    folders_json TEXT NOT NULL DEFAULT '[]',
    recently_deleted_json TEXT NOT NULL DEFAULT '[]',
    errors_json TEXT NOT NULL DEFAULT '[]',
    counts_json TEXT NOT NULL DEFAULT '{}'
);
"""


def init_notes_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.executescript(NOTES_SCHEMA_SQL)
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(notes)").fetchall()
        }
        if "folder_path" not in columns:
            conn.execute(
                "ALTER TABLE notes ADD COLUMN folder_path TEXT NOT NULL DEFAULT ''"
            )
        if "attachment_text_modified_at" not in columns:
            conn.execute(
                "ALTER TABLE notes ADD COLUMN attachment_text_modified_at "
                "TEXT NOT NULL DEFAULT ''"
            )


def _note_attachments(note: dict) -> list[dict]:
    attachments = note.get("attachments")
    return attachments if isinstance(attachments, list) else []


def note_has_attachments(note: dict) -> bool:
    if bool(note.get("has_attachments")):
        return True
    if _note_attachments(note):
        return True
    try:
        return int(note.get("attachment_count") or 0) > 0
    except (TypeError, ValueError):
        return False


def note_attachment_count(note: dict) -> int:
    attachments = _note_attachments(note)
    try:
        return max(len(attachments), int(note.get("attachment_count") or 0))
    except (TypeError, ValueError):
        return len(attachments)


def note_text(note: dict) -> str:
    locked = bool(note.get("password_protected"))
    if locked:
        return ""
    extracted = html_to_text(str(note.get("body_html") or ""))
    if extracted:
        return extracted
    return str(note.get("plaintext") or "").strip()


def note_source_hash(
    note: dict,
    content_text: str,
    *,
    locked: bool,
    has_attachments: bool,
    attachment_count: int,
    attachment_text_modified_at: str = "",
) -> str:
    parts = [
        str(note.get("account") or ""),
        str(note.get("account_id") or ""),
        str(note.get("folder") or ""),
        str(note.get("folder_id") or ""),
        str(note.get("folder_path") or ""),
        str(note.get("title") or note.get("name") or ""),
        str(note.get("created") or note.get("created_at") or ""),
        str(note.get("modified") or note.get("modified_at") or ""),
        "1" if locked else "0",
        "1" if has_attachments else "0",
        str(attachment_count),
        content_text,
    ]
    # Keep existing hashes stable until an attachment note's stripped body
    # text has actually been fetched and cached.
    if attachment_text_modified_at:
        parts.extend(
            ["attachment_text_modified", attachment_text_modified_at]
        )
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def note_fingerprint(note: dict) -> str:
    """Stable fingerprint for live-note stale checks before note updates/deletes."""
    parts = [
        str(note.get("id") or ""),
        str(note.get("account") or ""),
        str(note.get("folder") or ""),
        str(note.get("title") or note.get("name") or ""),
        str(note.get("modified") or note.get("modified_at") or ""),
        str(note.get("body_html") or ""),
        str(note.get("plaintext") or ""),
        "1" if note.get("password_protected") else "0",
        "1" if note_has_attachments(note) else "0",
        str(note_attachment_count(note)),
    ]
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def sync_notes_keyword_index(
    notes: list[dict],
    db_path: Path = DEFAULT_DB_PATH,
    *,
    folders: list[dict] | None = None,
    accounts: list[dict] | None = None,
) -> dict:
    """Mirror exported notes into SQLite metadata and FTS5 chunks incrementally."""
    init_notes_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    normalized_folders = normalize_folders(folders, accounts)
    folder_path_by_id: dict[tuple[str, str], str] = {}
    folder_path_by_name: dict[tuple[str, str], str] = {}
    for folder in normalized_folders:
        acct_key = folder.get("account_id") or str(folder.get("account") or "")
        folder_path_by_id[(acct_key, folder["id"])] = folder["path"]
        folder_path_by_name[(acct_key, folder["name"])] = folder["path"]

    with get_connection(db_path) as conn:
        existing_rows = conn.execute(
            "SELECT id, source_hash FROM notes"
        ).fetchall()
        existing_map = {row["id"]: row["source_hash"] for row in existing_rows}

        seen_ids: set[str] = set()
        changed_count = 0
        unchanged_count = 0
        skipped_deleted_folder = 0
        locked_count = 0
        attachment_notes_count = 0
        attachment_count = 0

        for note in notes:
            note_id = str(note.get("id") or "").strip()
            if not note_id:
                continue
            folder = str(note.get("folder") or "").strip()
            if folder.casefold() in EXCLUDED_FOLDERS:
                skipped_deleted_folder += 1
                continue

            seen_ids.add(note_id)
            acct_key = str(note.get("account_id") or note.get("account") or "")
            folder_id = str(note.get("folder_id") or "")
            folder_path = (
                folder_path_by_id.get((acct_key, folder_id))
                or folder_path_by_name.get((acct_key, folder))
                or f"/{folder}"
            )
            note = {**note, "folder_path": folder_path}
            locked = bool(note.get("password_protected"))
            content_text = note_text(note)
            attached = note_has_attachments(note)
            att_count = note_attachment_count(note)
            if locked:
                locked_count += 1
            if attached:
                attachment_notes_count += 1
                attachment_count += att_count

            title = str(note.get("title") or note.get("name") or "")
            attachment_text_modified_at = str(
                note.get("_attachment_text_modified_at") or ""
            )
            source_hash = note_source_hash(
                note,
                content_text,
                locked=locked,
                has_attachments=attached,
                attachment_count=att_count,
                attachment_text_modified_at=attachment_text_modified_at,
            )
            if existing_map.get(note_id) == source_hash:
                unchanged_count += 1
                continue

            conn.execute("DELETE FROM notes_fts WHERE note_id = ?", (note_id,))
            if not locked:
                indexable = f"{title}\n\n{content_text}" if title else content_text
                for idx, chunk in enumerate(chunk_text(indexable)):
                    conn.execute(
                        """
                        INSERT INTO notes_fts (note_id, chunk_index, content)
                        VALUES (?, ?, ?)
                        """,
                        (note_id, idx, chunk),
                    )
            conn.execute(
                """
                INSERT OR REPLACE INTO notes (
                    id, account, account_id, folder, folder_id, folder_path, title,
                    content, created_at, modified_at, source_hash,
                    has_attachments, attachment_count, locked, indexed_at,
                    attachment_text_modified_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    note_id,
                    str(note.get("account") or ""),
                    str(note.get("account_id") or ""),
                    folder,
                    folder_id,
                    folder_path,
                    title,
                    content_text,
                    str(note.get("created") or note.get("created_at") or ""),
                    str(note.get("modified") or note.get("modified_at") or ""),
                    source_hash,
                    1 if attached else 0,
                    att_count,
                    1 if locked else 0,
                    now_iso,
                    attachment_text_modified_at,
                ),
            )
            changed_count += 1

        removed_count = 0
        for old_id in set(existing_map) - seen_ids:
            conn.execute("DELETE FROM notes_fts WHERE note_id = ?", (old_id,))
            conn.execute("DELETE FROM notes WHERE id = ?", (old_id,))
            removed_count += 1

        totals = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN locked = 0 THEN 1 ELSE 0 END) AS indexed,
                SUM(CASE WHEN locked = 1 THEN 1 ELSE 0 END) AS locked,
                SUM(has_attachments) AS attachment_notes,
                SUM(attachment_count) AS attachments
            FROM notes
            """
        ).fetchone()

    return {
        "indexed_notes": changed_count,
        "unchanged_notes": unchanged_count,
        "removed_notes": removed_count,
        "skipped_deleted_folder": skipped_deleted_folder,
        "total_mirrored": int(totals["total"] or 0),
        "indexed_count": int(totals["indexed"] or 0),
        "locked_count": int(totals["locked"] or 0),
        "attachment_notes_count": int(totals["attachment_notes"] or 0),
        "attachment_count": int(totals["attachments"] or 0),
    }


def save_notes_sync_state(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    last_sync_at: str | None,
    last_error: str = "",
    accounts: list[dict] | None = None,
    folders: list[dict] | None = None,
    recently_deleted: list[dict] | None = None,
    errors: list[dict] | None = None,
    counts: dict | None = None,
) -> None:
    init_notes_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO notes_sync_state (
                id, last_sync_at, last_error, accounts_json, folders_json,
                recently_deleted_json, errors_json, counts_json
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                last_sync_at = excluded.last_sync_at,
                last_error = excluded.last_error,
                accounts_json = excluded.accounts_json,
                folders_json = excluded.folders_json,
                recently_deleted_json = excluded.recently_deleted_json,
                errors_json = excluded.errors_json,
                counts_json = excluded.counts_json
            """,
            (
                last_sync_at,
                last_error,
                json.dumps(accounts or []),
                json.dumps(folders or []),
                json.dumps(recently_deleted or []),
                json.dumps(errors or []),
                json.dumps(counts or {}),
            ),
        )


def mark_notes_sync_error(
    db_path: Path = DEFAULT_DB_PATH,
    error: str = "",
) -> None:
    init_notes_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id FROM notes_sync_state WHERE id = 1"
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE notes_sync_state SET last_error = ? WHERE id = 1",
                (error,),
            )
        else:
            conn.execute(
                """
                INSERT INTO notes_sync_state (id, last_sync_at, last_error)
                VALUES (1, NULL, ?)
                """,
                (error,),
            )


def get_notes_sync_state(db_path: Path = DEFAULT_DB_PATH) -> dict:
    init_notes_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT last_sync_at, last_error, accounts_json, folders_json,
                   recently_deleted_json, errors_json, counts_json
            FROM notes_sync_state
            WHERE id = 1
            """
        ).fetchone()
        mirror_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN locked = 0 THEN 1 ELSE 0 END) AS indexed,
                SUM(CASE WHEN locked = 1 THEN 1 ELSE 0 END) AS locked,
                SUM(has_attachments) AS attachment_notes,
                SUM(attachment_count) AS attachments
            FROM notes
            """
        ).fetchone()

    def _loads(raw: str, fallback):
        try:
            parsed = json.loads(raw or "")
        except (TypeError, json.JSONDecodeError):
            return fallback
        return parsed if isinstance(parsed, type(fallback)) else fallback

    counts = _loads(row["counts_json"], {}) if row else {}
    return {
        "last_sync_at": row["last_sync_at"] if row else None,
        "last_error": row["last_error"] if row else "",
        "accounts": _loads(row["accounts_json"], []) if row else [],
        "folders": _loads(row["folders_json"], []) if row else [],
        "recently_deleted": _loads(row["recently_deleted_json"], []) if row else [],
        "errors": _loads(row["errors_json"], []) if row else [],
        "export_counts": counts,
        "mirror_counts": {
            "total": int(mirror_row["total"] or 0),
            "indexed_count": int(mirror_row["indexed"] or 0),
            "locked_count": int(mirror_row["locked"] or 0),
            "attachment_notes_count": int(mirror_row["attachment_notes"] or 0),
            "attachment_count": int(mirror_row["attachments"] or 0),
        },
    }


def get_attachment_text_cache(
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, dict[str, str]]:
    """Return cached stripped text metadata for unlocked attachment notes."""
    init_notes_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, modified_at, content, attachment_text_modified_at
            FROM notes
            WHERE has_attachments = 1 AND locked = 0
            """
        ).fetchall()
    return {
        str(row["id"]): {
            "modified_at": str(row["modified_at"] or ""),
            "content": str(row["content"] or ""),
            "attachment_text_modified_at": str(
                row["attachment_text_modified_at"] or ""
            ),
        }
        for row in rows
    }


def get_mirrored_note(
    note_id: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict | None:
    """Return one editable mirrored note without exposing locked/deleted notes."""
    clean_id = (note_id or "").strip()
    if not clean_id:
        return None
    init_notes_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, account, account_id, folder, folder_id, folder_path,
                   title, content, modified_at, has_attachments, attachment_count, locked
            FROM notes
            WHERE id = ? AND locked = 0
            """,
            (clean_id,),
        ).fetchone()
    if not row or str(row["folder"] or "").casefold() in EXCLUDED_FOLDERS:
        return None
    title = str(row["title"] or "")
    content = str(row["content"] or "")
    folder = str(row["folder"] or "")
    return {
        "id": row["id"],
        "account": row["account"],
        "account_id": row["account_id"],
        "folder": folder,
        "folder_id": row["folder_id"],
        "folder_path": str(row["folder_path"] or f"/{folder}"),
        "title": title,
        "content": content,
        "body": note_body_text(title, content),
        "modified_at": row["modified_at"],
        "has_attachments": bool(row["has_attachments"]),
        "attachment_count": int(row["attachment_count"] or 0),
    }


def list_recent_notes(
    limit: int = 20,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    init_notes_db(db_path)
    safe_limit = max(1, min(int(limit), 200))
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, account, account_id, folder, folder_id, folder_path,
                   title, content, modified_at,
                   has_attachments, attachment_count, locked
            FROM notes
            WHERE locked = 0
            ORDER BY modified_at DESC, indexed_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()
    results: list[dict] = []
    for row in rows:
        results.append(
            {
                "id": row["id"],
                "account": row["account"],
                "account_id": row["account_id"],
                "folder": row["folder"],
                "folder_id": row["folder_id"],
                "folder_path": str(row["folder_path"] or f"/{row['folder']}"),
                "title": row["title"],
                "modified_at": row["modified_at"],
                "has_attachments": bool(row["has_attachments"]),
                "attachment_count": int(row["attachment_count"] or 0),
                "excerpt": excerpt(row["content"] or "", 220),
            }
        )
    return results


def search_notes_keyword_chunks(
    query: str,
    limit: int = 5,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    init_notes_db(db_path)
    fts_query = _build_safe_fts_query(query)
    if not fts_query:
        return []
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT notes_fts.note_id AS note_id,
                   notes_fts.chunk_index AS chunk_index,
                   notes_fts.content AS content,
                   bm25(notes_fts) AS rank,
                   n.account, n.folder, n.folder_path, n.title,
                   n.modified_at, n.created_at,
                   n.has_attachments, n.attachment_count
            FROM notes_fts
            JOIN notes AS n ON n.id = notes_fts.note_id
            WHERE notes_fts MATCH ? AND n.locked = 0
            ORDER BY rank ASC
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()

    return [
        {
            "note_id": row["note_id"],
            "account": row["account"],
            "folder": row["folder"],
            "folder_path": row["folder_path"] or f"/{row['folder']}",
            "title": row["title"],
            "chunk_index": int(row["chunk_index"]),
            "content": row["content"],
            "score": float(-row["rank"]),
            "has_attachments": bool(row["has_attachments"]),
            "attachment_count": int(row["attachment_count"] or 0),
            "modified_at": row["modified_at"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _notes_point_id(note_id: str, chunk_index: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"note:{note_id}:{chunk_index}"))


def _ensure_notes_collection(client: QdrantClient, vector_size: int) -> None:
    existing = {c.name for c in client.get_collections().collections}
    if NOTES_COLLECTION_NAME not in existing:
        client.create_collection(
            collection_name=NOTES_COLLECTION_NAME,
            vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
        )


def sync_notes_vector_index(
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
) -> dict:
    """Incrementally sync mirrored notes into the notes Qdrant collection."""
    init_notes_db(db_path)
    qdrant_path.mkdir(parents=True, exist_ok=True)

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, account, folder, folder_path, title, content, modified_at,
                   source_hash, has_attachments, attachment_count
            FROM notes
            WHERE locked = 0
            ORDER BY id
            """
        ).fetchall()

    desired: list[tuple[str, dict]] = []
    for row in rows:
        title = row["title"] or ""
        content = row["content"] or ""
        indexable = f"{title}\n\n{content}" if title else content
        for idx, chunk in enumerate(chunk_text(indexable)):
            pid = _notes_point_id(row["id"], idx)
            payload = {
                "note_id": row["id"],
                "account": row["account"],
                "folder": row["folder"],
                "folder_path": row["folder_path"] or f"/{row['folder']}",
                "title": title,
                "chunk_index": idx,
                "source_hash": row["source_hash"],
                "content": chunk,
                "has_attachments": bool(row["has_attachments"]),
                "attachment_count": int(row["attachment_count"] or 0),
                "modified_at": row["modified_at"],
            }
            desired.append((pid, payload))

    client = QdrantClient(path=str(qdrant_path))
    try:
        existing_names = {c.name for c in client.get_collections().collections}
        collection_exists = NOTES_COLLECTION_NAME in existing_names

        if not desired:
            if collection_exists:
                client.delete_collection(NOTES_COLLECTION_NAME)
            return {
                "indexed_chunks": 0,
                "embedded_chunks": 0,
                "removed_chunks": 0,
            }

        existing_hashes: dict[str, str] = {}
        if collection_exists:
            offset = None
            while True:
                records, next_offset = client.scroll(
                    collection_name=NOTES_COLLECTION_NAME,
                    limit=512,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                for record in records:
                    payload = record.payload or {}
                    existing_hashes[str(record.id)] = str(payload.get("source_hash") or "")
                if next_offset is None:
                    break
                offset = next_offset

        desired_ids = {pid for pid, _payload in desired}
        stale_ids = [pid for pid in existing_hashes if pid not in desired_ids]
        changed = [
            (pid, payload)
            for pid, payload in desired
            if existing_hashes.get(pid) != payload["source_hash"]
        ]

        if changed:
            vectors = embed_fn([payload["content"] for _pid, payload in changed])
            _ensure_notes_collection(client, vector_size=len(vectors[0]))
            points = [
                PointStruct(id=pid, vector=vec, payload=payload)
                for (pid, payload), vec in zip(changed, vectors, strict=True)
            ]
            client.upsert(collection_name=NOTES_COLLECTION_NAME, points=points)

        if stale_ids:
            client.delete(
                collection_name=NOTES_COLLECTION_NAME,
                points_selector=stale_ids,
            )

        return {
            "indexed_chunks": len(desired),
            "embedded_chunks": len(changed),
            "removed_chunks": len(stale_ids),
        }
    finally:
        client.close()


def search_notes_vector_chunks(
    query: str,
    limit: int = 5,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
) -> list[dict]:
    cleaned = query.strip()
    if not cleaned or not qdrant_path.is_dir():
        return []
    client = QdrantClient(path=str(qdrant_path))
    try:
        if NOTES_COLLECTION_NAME not in {
            c.name for c in client.get_collections().collections
        }:
            return []
        query_vec = embed_fn([cleaned])[0]
        response = client.query_points(
            collection_name=NOTES_COLLECTION_NAME,
            query=query_vec,
            limit=limit,
            with_payload=True,
        )
        results: list[dict] = []
        for hit in response.points:
            payload = hit.payload or {}
            results.append(
                {
                    "note_id": payload["note_id"],
                    "account": payload.get("account", ""),
                    "folder": payload.get("folder", ""),
                    "folder_path": payload.get("folder_path")
                    or f"/{payload.get('folder', '')}",
                    "title": payload.get("title", ""),
                    "chunk_index": int(payload.get("chunk_index", 0)),
                    "content": payload.get("content", ""),
                    "score": float(hit.score),
                    "has_attachments": bool(payload.get("has_attachments")),
                    "attachment_count": int(payload.get("attachment_count") or 0),
                    "modified_at": payload.get("modified_at", ""),
                }
            )
        return results
    except Exception:
        # A dimension/model mismatch should fall back to keyword-only retrieval.
        return []
    finally:
        client.close()


def hybrid_retrieve_notes(
    query: str,
    limit: int = 5,
    max_context_chars: int = 5000,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
) -> list[dict]:
    """Fuse note FTS5 and vector hits with RRF and verify against the mirror."""
    kw_hits = search_notes_keyword_chunks(query, limit=limit * 2, db_path=db_path)
    try:
        vec_hits = search_notes_vector_chunks(
            query,
            limit=limit * 2,
            qdrant_path=qdrant_path,
            embed_fn=embed_fn,
        )
    except Exception:
        vec_hits = []

    fused: dict[tuple[str, int], dict] = {}
    rrf_k = 60.0
    for rank, item in enumerate(kw_hits, start=1):
        key = (item["note_id"], item["chunk_index"])
        entry = fused.setdefault(
            key,
            {
                **item,
                "rrf_score": 0.0,
                "matched_by": [],
            },
        )
        entry["rrf_score"] += 1.0 / (rrf_k + rank)
        entry["matched_by"].append("keyword")

    for rank, item in enumerate(vec_hits, start=1):
        key = (item["note_id"], item["chunk_index"])
        entry = fused.setdefault(
            key,
            {
                **item,
                "rrf_score": 0.0,
                "matched_by": [],
            },
        )
        entry["rrf_score"] += 1.0 / (rrf_k + rank)
        entry["matched_by"].append("semantic")

    ranked = sorted(fused.values(), key=lambda x: x["rrf_score"], reverse=True)

    init_notes_db(db_path)
    verified: list[dict] = []
    total_chars = 0
    with get_connection(db_path) as conn:
        for item in ranked:
            row = conn.execute(
                """
                SELECT id, account, folder, folder_path, title, content, modified_at,
                       has_attachments, attachment_count, locked
                FROM notes
                WHERE id = ?
                """,
                (item["note_id"],),
            ).fetchone()
            if not row or int(row["locked"] or 0) == 1:
                continue
            content = item.get("content") or row["content"]
            if total_chars + len(content) > max_context_chars and verified:
                break
            verified.append(
                {
                    "note_id": row["id"],
                    "account": row["account"],
                    "folder": row["folder"],
                    "folder_path": row["folder_path"] or f"/{row['folder']}",
                    "title": row["title"],
                    "chunk_index": int(item.get("chunk_index", 0)),
                    "content": content,
                    "rrf_score": round(float(item["rrf_score"]), 5),
                    "matched_by": list(item["matched_by"]),
                    "has_attachments": bool(row["has_attachments"]),
                    "attachment_count": int(row["attachment_count"] or 0),
                    "modified_at": row["modified_at"],
                }
            )
            total_chars += len(content)
            if len(verified) >= limit:
                break
    return verified


def list_folder_notes(
    *,
    account_id: str = "",
    account: str = "",
    folder_id: str = "",
    limit: int = 300,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """List live mirrored notes directly in one folder, or all in an account."""
    init_notes_db(db_path)
    safe_limit = max(1, min(int(limit), 1000))
    clauses = ["locked = 0"]
    params: list[object] = []
    clean_account_id = (account_id or "").strip()
    clean_account = (account or "").strip()
    if clean_account_id:
        clauses.append("account_id = ?")
        params.append(clean_account_id)
    elif clean_account:
        clauses.append("account = ?")
        params.append(clean_account)
    else:
        return {"notes": [], "total_count": 0, "truncated": False}
    clean_folder_id = (folder_id or "").strip()
    if clean_folder_id:
        clauses.append("folder_id = ?")
        params.append(clean_folder_id)
    excluded = sorted(EXCLUDED_FOLDERS)
    placeholders = ",".join("?" for _ in excluded)
    clauses.append(f"LOWER(folder) NOT IN ({placeholders})")
    params.extend(excluded)
    where_sql = " AND ".join(clauses)
    with get_connection(db_path) as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM notes WHERE {where_sql}",
            params,
        ).fetchone()["n"]
        rows = conn.execute(
            f"""
            SELECT id, account, account_id, folder, folder_id, folder_path,
                   title, content, modified_at,
                   has_attachments, attachment_count
            FROM notes
            WHERE {where_sql}
            ORDER BY modified_at DESC, title COLLATE NOCASE ASC
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    notes = [
        {
            "id": row["id"],
            "account": row["account"],
            "account_id": row["account_id"],
            "folder": row["folder"],
            "folder_id": row["folder_id"],
            "folder_path": str(row["folder_path"] or f"/{row['folder']}"),
            "title": row["title"],
            "modified_at": row["modified_at"],
            "has_attachments": bool(row["has_attachments"]),
            "attachment_count": int(row["attachment_count"] or 0),
            "excerpt": excerpt(row["content"] or "", 180),
        }
        for row in rows
    ]
    return {
        "notes": notes,
        "total_count": int(total or 0),
        "truncated": int(total or 0) > len(notes),
    }
