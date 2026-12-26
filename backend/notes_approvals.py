"""Approval-gated Apple Notes writes (create/update/delete).

Reuses the existing ``approval_requests`` table with action types
``note_create``, ``note_update``, and ``note_delete``. Every proposal stores a
canonical JSON payload and SHA-256 hash, has a single-use pending status, and
binds updates/deletes to the live note's baseline fingerprint so stale or
attachment-bearing notes cannot be overwritten unexpectedly.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.db import DEFAULT_DB_PATH, get_connection, init_db
from backend.notes_index import (
    EXCLUDED_FOLDERS,
    note_attachment_count,
    note_fingerprint,
    note_has_attachments,
)
from backend.notes_mcp import (
    NotesMCPClient,
    notes_create,
    notes_delete,
    notes_get,
    notes_update,
)
from backend.notes_service import mark_notes_stale
from backend.notes_text import html_to_text, note_body_text

NOTE_ACTION_TYPES = ("note_create", "note_update", "note_delete")
_UPDATE_MODES = ("replace", "append")
_DECISION_LOCK = threading.RLock()


def _canonical_spec(spec: dict) -> str:
    return json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def note_proposal_hash(action_type: str, spec: dict) -> str:
    raw = f"{action_type}:{_canonical_spec(spec)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _extract_live_note(response: dict, note_id: str) -> dict:
    note = response.get("note") if isinstance(response, dict) else None
    if not isinstance(note, dict):
        raise RuntimeError(f"Apple Note not found: {note_id}")
    return note


def _attachment_block_message(note: dict) -> str:
    count = note_attachment_count(note)
    label = f"{count} attachment" + ("" if count == 1 else "s")
    return (
        f"This Apple Note has {label} (images or PDFs). Full-body edits are "
        "blocked so attachments are not stripped from Notes. Edit it directly "
        "in Notes.app instead."
    )


def _normalize_update_mode(mode: str | None) -> str:
    clean_mode = (mode or "replace").strip().lower()
    if clean_mode not in _UPDATE_MODES:
        raise ValueError("Update mode must be 'replace' or 'append'.")
    return clean_mode


def _live_editable_body(live: dict, title: str) -> str:
    extracted = html_to_text(str(live.get("body_html") or ""))
    if extracted.strip():
        return note_body_text(title, extracted)
    return note_body_text(title, str(live.get("plaintext") or ""))


def _append_note_content(existing_body: str, addition: str) -> str:
    existing = (existing_body or "").replace("\r\n", "\n").replace("\r", "\n")
    addition = (addition or "").replace("\r\n", "\n").replace("\r", "\n")
    addition = addition.strip("\n")
    existing = existing.strip("\n")
    if not existing.strip():
        return addition
    return f"{existing}\n\n{addition}"


def _insert_note_proposal(
    *,
    action_type: str,
    spec: dict,
    approval_id: str,
    payload_hash: str,
    now_iso: str,
    db_path: Path,
) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO approval_requests (
                id, action_type, target_path, payload_sha256, status, created_at
            )
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (approval_id, action_type, _canonical_spec(spec), payload_hash, now_iso),
        )


def _present(
    *,
    approval_id: str,
    action_type: str,
    spec: dict,
    payload_sha256: str,
    status: str,
    created_at: str,
) -> dict:
    action = spec.get("action") or action_type.removeprefix("note_")
    account = str(spec.get("account") or "")
    folder = str(spec.get("folder") or "")
    title = str(spec.get("title") or spec.get("original_title") or "")
    target_display = f"Apple Notes / {account} / {folder} / {title}".strip()
    item = {
        "id": approval_id,
        "action_type": action_type,
        "action": action,
        "target_display": target_display,
        "account": account,
        "folder": folder,
        "folder_id": str(spec.get("folder_id") or ""),
        "title": title,
        "payload_sha256": payload_sha256,
        "status": status,
        "created_at": created_at,
    }
    if action == "create":
        item["content"] = str(spec.get("content") or "")
        item["final_content"] = item["content"]
    elif action == "update":
        item["note_id"] = str(spec.get("note_id") or "")
        item["original_title"] = str(spec.get("original_title") or "")
        item["content"] = str(spec.get("content") or "")
        item["final_content"] = item["content"]
        item["mode"] = str(spec.get("mode") or "replace")
        if item["mode"] == "append":
            item["added_content"] = str(spec.get("added_content") or "")
        item["base_sha256"] = str(spec.get("base_sha256") or "")
        item["base_modified"] = str(spec.get("base_modified") or "")
    elif action == "delete":
        item["note_id"] = str(spec.get("note_id") or "")
        item["destination_preview"] = str(spec.get("destination_preview") or "")
        item["base_sha256"] = str(spec.get("base_sha256") or "")
    return item


def create_note_proposal(
    account: str,
    folder: str,
    title: str,
    content: str,
    *,
    folder_id: str = "",
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    init_db(db_path)
    clean_account = (account or "").strip()
    clean_folder = (folder or "").strip()
    clean_title = (title or "").strip()
    if not clean_account or not clean_folder:
        raise ValueError("Account and folder are required.")
    if not clean_title:
        raise ValueError("Note title cannot be empty.")
    if not (content or "").strip():
        raise ValueError("Note content cannot be empty.")

    approval_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    spec = {
        "action": "create",
        "account": clean_account,
        "folder": clean_folder,
        "folder_id": (folder_id or "").strip(),
        "title": clean_title,
        "content": content,
    }
    payload_hash = note_proposal_hash("note_create", spec)
    _insert_note_proposal(
        action_type="note_create",
        spec=spec,
        approval_id=approval_id,
        payload_hash=payload_hash,
        now_iso=now_iso,
        db_path=db_path,
    )
    return _present(
        approval_id=approval_id,
        action_type="note_create",
        spec=spec,
        payload_sha256=payload_hash,
        status="pending",
        created_at=now_iso,
    )


def create_note_update_proposal(
    note_id: str,
    content: str,
    *,
    title: str | None = None,
    mode: str = "replace",
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    init_db(db_path)
    clean_id = (note_id or "").strip()
    if not clean_id:
        raise ValueError("note_id is required.")
    clean_mode = _normalize_update_mode(mode)
    if not (content or "").strip():
        raise ValueError("New note content cannot be empty.")

    live = _extract_live_note(notes_get(clean_id, client=client), clean_id)
    if live.get("password_protected"):
        raise ValueError("Locked Apple Notes cannot be edited by automation.")
    if note_has_attachments(live):
        raise ValueError(_attachment_block_message(live))

    live_title = str(live.get("title") or live.get("name") or "")
    new_title = (title or "").strip() or live_title
    if not new_title:
        raise ValueError("Note title cannot be empty.")
    base_sha256 = note_fingerprint(live)

    final_content = content
    extra_spec: dict[str, str] = {}
    if clean_mode == "append":
        existing_body = _live_editable_body(live, live_title)
        final_content = _append_note_content(existing_body, content)
        extra_spec["added_content"] = content

    approval_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    spec = {
        "action": "update",
        "mode": clean_mode,
        "note_id": clean_id,
        "account": str(live.get("account") or ""),
        "folder": str(live.get("folder") or ""),
        "original_title": live_title,
        "title": new_title,
        "content": final_content,
        **extra_spec,
        "base_sha256": base_sha256,
        "base_modified": str(live.get("modified") or ""),
    }
    payload_hash = note_proposal_hash("note_update", spec)
    _insert_note_proposal(
        action_type="note_update",
        spec=spec,
        approval_id=approval_id,
        payload_hash=payload_hash,
        now_iso=now_iso,
        db_path=db_path,
    )
    return _present(
        approval_id=approval_id,
        action_type="note_update",
        spec=spec,
        payload_sha256=payload_hash,
        status="pending",
        created_at=now_iso,
    )


def create_note_delete_proposal(
    note_id: str,
    *,
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    init_db(db_path)
    clean_id = (note_id or "").strip()
    if not clean_id:
        raise ValueError("note_id is required.")

    live = _extract_live_note(notes_get(clean_id, client=client), clean_id)
    if live.get("password_protected"):
        raise ValueError("Locked Apple Notes cannot be moved by automation.")
    folder = str(live.get("folder") or "")
    if folder.casefold() in EXCLUDED_FOLDERS:
        raise ValueError(
            f"Note is already in {folder}; refusing a delete proposal that could "
            "permanently remove it."
        )

    account = str(live.get("account") or "")
    title = str(live.get("title") or live.get("name") or "")
    destination_preview = (
        f"Apple Notes / {account} / Recently Deleted "
        f"(fallback: Second Brain Trash in {account})"
    )
    approval_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    spec = {
        "action": "delete",
        "note_id": clean_id,
        "account": account,
        "folder": folder,
        "title": title,
        "base_sha256": note_fingerprint(live),
        "destination_preview": destination_preview,
    }
    payload_hash = note_proposal_hash("note_delete", spec)
    _insert_note_proposal(
        action_type="note_delete",
        spec=spec,
        approval_id=approval_id,
        payload_hash=payload_hash,
        now_iso=now_iso,
        db_path=db_path,
    )
    return _present(
        approval_id=approval_id,
        action_type="note_delete",
        spec=spec,
        payload_sha256=payload_hash,
        status="pending",
        created_at=now_iso,
    )


def list_pending_note_proposals(db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, action_type, target_path, payload_sha256, status, created_at
            FROM approval_requests
            WHERE status = 'pending'
              AND action_type IN ('note_create', 'note_update', 'note_delete')
            ORDER BY created_at DESC
            """
        ).fetchall()
    results: list[dict] = []
    for row in rows:
        try:
            spec = json.loads(row["target_path"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(spec, dict):
            continue
        results.append(
            _present(
                approval_id=row["id"],
                action_type=row["action_type"],
                spec=spec,
                payload_sha256=row["payload_sha256"],
                status=row["status"],
                created_at=row["created_at"],
            )
        )
    return results


def decide_note_proposal(
    approval_id: str,
    approve: bool,
    *,
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    """Approve (execute once) or reject a pending Apple Notes write proposal."""
    with _DECISION_LOCK:
        return _decide_note_proposal_locked(
            approval_id,
            approve=approve,
            db_path=db_path,
            client=client,
        )


def _decide_note_proposal_locked(
    approval_id: str,
    approve: bool,
    *,
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, action_type, target_path, payload_sha256, status
            FROM approval_requests
            WHERE id = ?
            """,
            (approval_id,),
        ).fetchone()
        if not row or row["action_type"] not in NOTE_ACTION_TYPES:
            raise FileNotFoundError(f"Note approval request not found: {approval_id}")
        if row["status"] != "pending":
            raise RuntimeError(
                "Note proposal cannot be modified or replayed "
                f"(current status: {row['status']})."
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
            return {
                "id": approval_id,
                "action_type": row["action_type"],
                "status": "rejected",
            }
        action_type = row["action_type"]
        payload_sha256 = row["payload_sha256"]
        try:
            spec = json.loads(row["target_path"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Stored note proposal payload is invalid.") from exc
        if not isinstance(spec, dict):
            raise ValueError("Stored note proposal payload is invalid.")

    expected_hash = note_proposal_hash(action_type, spec)
    if expected_hash != payload_sha256:
        raise ValueError("Note proposal SHA-256 mismatch; refusing to execute.")

    presented = _present(
        approval_id=approval_id,
        action_type=action_type,
        spec=spec,
        payload_sha256=payload_sha256,
        status="pending",
        created_at="",
    )
    outcome_extra: dict = {}

    if action_type == "note_create":
        result = notes_create(
            str(spec.get("account") or ""),
            str(spec.get("folder") or ""),
            str(spec.get("title") or ""),
            str(spec.get("content") or ""),
            folder_id=str(spec.get("folder_id") or ""),
            client=client,
        )
        outcome_extra["note_id"] = str(result.get("id") or "")
    elif action_type == "note_update":
        note_id = str(spec.get("note_id") or "")
        live = _extract_live_note(notes_get(note_id, client=client), note_id)
        if live.get("password_protected"):
            raise RuntimeError("Locked Apple Notes cannot be edited by automation.")
        if note_has_attachments(live):
            raise RuntimeError(_attachment_block_message(live))
        if note_fingerprint(live) != spec.get("base_sha256"):
            raise RuntimeError(
                "Note changed after this proposal was prepared; reject it or "
                "prepare a fresh proposal."
            )
        notes_update(
            note_id,
            str(spec.get("title") or ""),
            str(spec.get("content") or ""),
            client=client,
        )
        outcome_extra["note_id"] = note_id
    else:
        note_id = str(spec.get("note_id") or "")
        live = _extract_live_note(notes_get(note_id, client=client), note_id)
        if live.get("password_protected"):
            raise RuntimeError("Locked Apple Notes cannot be moved by automation.")
        folder = str(live.get("folder") or "")
        if folder.casefold() in EXCLUDED_FOLDERS:
            raise RuntimeError(
                f"Note is already in {folder}; refusing to delete it again."
            )
        if note_fingerprint(live) != spec.get("base_sha256"):
            raise RuntimeError(
                "Note changed after this proposal was prepared; reject it or "
                "prepare a fresh proposal."
            )
        result = notes_delete(note_id, client=client)
        outcome_extra["note_id"] = note_id
        outcome_extra["destination"] = str(result.get("destination") or "Recently Deleted")

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE approval_requests
            SET status = 'executed', decided_at = ?, executed_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (now_iso, now_iso, approval_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                "Note proposal was already decided before execution finished."
            )

    mark_notes_stale(db_path)
    return {
        "id": approval_id,
        "action_type": action_type,
        "status": "executed",
        "target_display": presented["target_display"],
        **outcome_extra,
    }
