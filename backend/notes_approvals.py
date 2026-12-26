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
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import get_notes_attachment_edits_enabled
from backend.db import DEFAULT_DB_PATH, get_connection, init_db
from backend.notes_attachment_edit import (
    AttachmentEditError,
    attachment_metadata_digest,
    attachment_raw_digest,
    attachment_view,
    normalize_segment_text,
    parse_attachment_body,
    preview_with_placeholders,
    render_attachment_body,
    segment_texts,
)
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
    notes_get_raw,
    notes_replace_html,
    notes_update,
)
from backend.notes_service import get_folder_path, mark_notes_stale
from backend.notes_text import html_to_text, note_body_text

NOTE_ACTION_TYPES = ("note_create", "note_update", "note_delete")
_UPDATE_MODES = ("replace", "append", "attachment_text")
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
        raise ValueError(
            "Update mode must be 'replace', 'append', or 'attachment_text'."
        )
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
    folder_path = str(spec.get("folder_path") or (f"/{folder}" if folder else ""))
    title = str(spec.get("title") or spec.get("original_title") or "")
    target_parts = [f"Apple Notes / {account}" if account else "Apple Notes"]
    if folder_path:
        target_parts.append(folder_path)
    if title:
        target_parts.append(title)
    target_display = " · ".join(target_parts[:2]) + (
        f" / {title}" if len(target_parts) == 3 else ""
    )
    item = {
        "id": approval_id,
        "action_type": action_type,
        "action": action,
        "target_display": target_display,
        "account": account,
        "folder": folder,
        "folder_id": str(spec.get("folder_id") or ""),
        "folder_path": folder_path,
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
        item["mode"] = str(spec.get("mode") or "replace")
        item["base_sha256"] = str(spec.get("base_sha256") or "")
        item["base_modified"] = str(spec.get("base_modified") or "")
        if item["mode"] == "attachment_text":
            segments_before = list(spec.get("segments_before") or [])
            segments_after = list(spec.get("segments_after") or [])
            attachments = list(spec.get("attachments") or [])
            item["segments_before"] = segments_before
            item["segments_after"] = segments_after
            item["attachments"] = attachments
            item["attachment_count"] = int(spec.get("attachment_count") or len(attachments))
            item["text_before"] = preview_with_placeholders(segments_before, attachments)
            item["final_content"] = preview_with_placeholders(segments_after, attachments)
            item["content"] = item["text_before"]
            item["attachments_unchanged"] = True
        else:
            item["content"] = str(spec.get("content") or "")
            item["final_content"] = item["content"]
            if item["mode"] == "append":
                item["added_content"] = str(spec.get("added_content") or "")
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
    clean_folder_id = (folder_id or "").strip()
    spec = {
        "action": "create",
        "account": clean_account,
        "folder": clean_folder,
        "folder_id": clean_folder_id,
        "folder_path": get_folder_path(
            account=clean_account,
            folder_id=clean_folder_id,
            db_path=db_path,
        ),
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
    segments: list[dict[str, Any]] | None = None,
    base_sha256: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    init_db(db_path)
    clean_id = (note_id or "").strip()
    if not clean_id:
        raise ValueError("note_id is required.")
    clean_mode = _normalize_update_mode(mode)

    live = _extract_live_note(notes_get(clean_id, client=client), clean_id)
    if live.get("password_protected"):
        raise ValueError("Locked Apple Notes cannot be edited by automation.")
    if note_has_attachments(live):
        if clean_mode != "attachment_text":
            raise ValueError(_attachment_block_message(live))
        return _create_attachment_text_proposal(
            clean_id,
            segments=segments,
            base_sha256=base_sha256,
            db_path=db_path,
            client=client,
        )
    if clean_mode == "attachment_text":
        raise ValueError("This note has no attachments; use replace or append mode.")
    if not (content or "").strip():
        raise ValueError("New note content cannot be empty.")

    live_title = str(live.get("title") or live.get("name") or "")
    new_title = (title or "").strip() or live_title
    if not new_title:
        raise ValueError("Note title cannot be empty.")
    base_sha256_value = note_fingerprint(live)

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
        "folder_id": str(live.get("folder_id") or ""),
        "folder_path": get_folder_path(
            account_id=str(live.get("account_id") or ""),
            account=str(live.get("account") or ""),
            folder_id=str(live.get("folder_id") or ""),
            db_path=db_path,
        ),
        "original_title": live_title,
        "title": new_title,
        "content": final_content,
        **extra_spec,
        "base_sha256": base_sha256_value,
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


def _live_title(live: dict) -> str:
    return str(live.get("title") or live.get("name") or "")


def _parse_live_attachment_note(live: dict):
    title = _live_title(live)
    attachments = live.get("attachments") if isinstance(live.get("attachments"), list) else []
    return parse_attachment_body(
        str(live.get("body_html") or ""),
        title=title,
        attachments=attachments,
        attachment_count=note_attachment_count(live),
    )


def _attachment_preview_descriptors(parsed) -> list[dict[str, Any]]:
    return attachment_view(parsed)["attachments"]


def get_attachment_edit_view(
    note_id: str,
    *,
    db_path: Path = DEFAULT_DB_PATH,
    client: NotesMCPClient | None = None,
) -> dict:
    """Fetch a live attachment note and return safe segments/placeholders."""
    clean_id = (note_id or "").strip()
    if not clean_id:
        raise ValueError("note_id is required.")
    live = _extract_live_note(notes_get_raw(clean_id, client=client), clean_id)
    if live.get("password_protected"):
        raise ValueError("Locked Apple Notes cannot be edited by automation.")
    if not note_has_attachments(live):
        raise ValueError("This note has no attachments.")
    parsed = _parse_live_attachment_note(live)
    view = attachment_view(parsed)
    account = str(live.get("account") or "")
    folder = str(live.get("folder") or "")
    folder_id = str(live.get("folder_id") or "")
    return {
        "note_id": clean_id,
        "title": _live_title(live),
        "account": account,
        "folder": folder,
        "folder_id": folder_id,
        "folder_path": get_folder_path(
            account_id=str(live.get("account_id") or ""),
            account=account,
            folder_id=folder_id,
            db_path=db_path,
        ),
        "modified_at": str(live.get("modified") or ""),
        "base_sha256": note_fingerprint(live),
        "attachment_count": note_attachment_count(live),
        "attachment_digest": attachment_raw_digest(parsed),
        "attachment_metadata_digest": attachment_metadata_digest(live.get("attachments")),
        "segments": view["segments"],
        "attachments": view["attachments"],
    }


def _normalize_segment_submission(
    segments: list[dict[str, Any]] | None,
    expected_count: int,
) -> list[str]:
    if not isinstance(segments, list):
        raise ValueError("Attachment text segments are required.")
    if len(segments) != expected_count:
        raise ValueError(
            "The number of editable text segments does not match the note."
        )
    by_id: dict[int, str] = {}
    for item in segments:
        if not isinstance(item, dict):
            raise ValueError("Each text segment must include an id and text.")
        raw_id = item.get("id")
        if isinstance(raw_id, bool):
            raise ValueError("Invalid text segment id.")
        try:
            seg_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid text segment id.") from exc
        if seg_id < 0 or seg_id >= expected_count or seg_id in by_id:
            raise ValueError("Invalid or duplicate text segment id.")
        by_id[seg_id] = normalize_segment_text(item.get("text"))
    return [by_id[index] for index in range(expected_count)]


def _create_attachment_text_proposal(
    clean_id: str,
    *,
    segments: list[dict[str, Any]] | None,
    base_sha256: str | None,
    db_path: Path,
    client: NotesMCPClient | None,
) -> dict:
    if not get_notes_attachment_edits_enabled():
        raise ValueError(
            "Attachment text editing is currently disabled until the live "
            "preservation test passes. Attachment notes remain read-only."
        )
    live = _extract_live_note(notes_get_raw(clean_id, client=client), clean_id)
    if live.get("password_protected"):
        raise ValueError("Locked Apple Notes cannot be edited by automation.")
    if not note_has_attachments(live):
        raise ValueError("This note has no attachments; use replace or append mode.")
    live_fingerprint = note_fingerprint(live)
    submitted_base = (base_sha256 or "").strip()
    if not submitted_base:
        raise ValueError("A baseline fingerprint is required for attachment edits.")
    if submitted_base != live_fingerprint:
        raise RuntimeError(
            "Note changed after the attachment editor was loaded; reload the "
            "note and prepare a fresh proposal."
        )
    parsed = _parse_live_attachment_note(live)
    before_texts = segment_texts(parsed)
    submitted_texts = _normalize_segment_submission(segments, len(before_texts))
    if submitted_texts == before_texts:
        raise ValueError("No text changes were made to the attachment note.")
    attachments_meta = live.get("attachments") if isinstance(live.get("attachments"), list) else []
    count = note_attachment_count(live)
    final_html = render_attachment_body(parsed, submitted_texts)
    after_parsed = parse_attachment_body(
        final_html,
        title=_live_title(live),
        attachments=attachments_meta,
        attachment_count=count,
    )
    if after_parsed.attachment_raws != parsed.attachment_raws:
        raise RuntimeError(
            "Attachment markup changed while preparing the edit; edit was blocked."
        )
    after_texts = segment_texts(after_parsed)
    descriptors = _attachment_preview_descriptors(after_parsed)
    account = str(live.get("account") or "")
    folder = str(live.get("folder") or "")
    folder_id = str(live.get("folder_id") or "")
    approval_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    spec = {
        "action": "update",
        "mode": "attachment_text",
        "note_id": clean_id,
        "account": account,
        "folder": folder,
        "folder_id": folder_id,
        "folder_path": get_folder_path(
            account_id=str(live.get("account_id") or ""),
            account=account,
            folder_id=folder_id,
            db_path=db_path,
        ),
        "original_title": _live_title(live),
        "title": _live_title(live),
        "segments_before": before_texts,
        "segments_after": after_texts,
        "attachments": descriptors,
        "attachment_count": count,
        "attachment_digest": attachment_raw_digest(parsed),
        "attachment_metadata_digest": attachment_metadata_digest(attachments_meta),
        "base_sha256": live_fingerprint,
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
        "folder_id": str(live.get("folder_id") or ""),
        "folder_path": get_folder_path(
            account_id=str(live.get("account_id") or ""),
            account=account,
            folder_id=str(live.get("folder_id") or ""),
            db_path=db_path,
        ),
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


def _mark_proposal_failed(db_path: Path, approval_id: str) -> None:
    failed_at = datetime.now(timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'failed', decided_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (failed_at, approval_id),
        )


def _save_note_snapshot(
    db_path: Path,
    approval_id: str,
    spec: dict,
    live: dict,
    parsed,
) -> tuple[Path, str]:
    snapshots_dir = db_path.parent / "note_snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(snapshots_dir, 0o700)
    except OSError:
        pass
    raw_body = str(live.get("body_html") or "")
    payload = {
        "approval_id": approval_id,
        "note_id": str(spec.get("note_id") or ""),
        "title": _live_title(live),
        "account": str(live.get("account") or ""),
        "folder": str(live.get("folder") or ""),
        "folder_id": str(live.get("folder_id") or ""),
        "folder_path": str(spec.get("folder_path") or ""),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "base_sha256": str(spec.get("base_sha256") or ""),
        "attachment_digest": attachment_raw_digest(parsed),
        "attachment_metadata_digest": attachment_metadata_digest(live.get("attachments")),
        "raw_body_html": raw_body,
        "attachments": live.get("attachments") or [],
    }
    snapshot_path = snapshots_dir / f"{approval_id}.json"
    tmp_path = snapshot_path.with_suffix(".json.tmp")
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, snapshot_path)
        os.chmod(snapshot_path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    # Verify the snapshot is readable and byte-identical before allowing a write.
    verified = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if (
        not isinstance(verified, dict)
        or verified.get("raw_body_html") != raw_body
        or attachment_metadata_digest(verified.get("attachments"))
        != attachment_metadata_digest(live.get("attachments"))
        or len(verified.get("attachments") or []) != note_attachment_count(live)
    ):
        raise RuntimeError("Snapshot verification failed; refusing to write the note.")
    expected_hash = hashlib.sha256(raw_body.encode("utf-8")).hexdigest()
    actual_hash = hashlib.sha256(
        str(verified.get("raw_body_html") or "").encode("utf-8")
    ).hexdigest()
    if expected_hash != actual_hash:
        raise RuntimeError("Snapshot body hash mismatch; refusing to write the note.")
    return snapshot_path, actual_hash


def _readback_matches(
    live: dict,
    *,
    original_static: dict[str, Any],
    parsed,
    expected_segment_texts: list[str] | None,
) -> tuple[bool, str]:
    if live.get("password_protected"):
        return False, "note became locked"
    for field in ("title", "account", "folder", "folder_id"):
        expected_value = original_static.get(field)
        if expected_value and str(live.get(field) or "") != str(expected_value):
            return False, f"{field} changed"
    if attachment_metadata_digest(live.get("attachments")) != (
        original_static.get("attachment_metadata_digest") or ""
    ):
        return False, "attachment metadata changed"
    if note_attachment_count(live) != int(original_static.get("attachment_count") or 0):
        return False, "attachment count changed"
    try:
        readback_parsed = _parse_live_attachment_note(live)
    except Exception:
        return False, "attachment markup could not be parsed after write"
    if readback_parsed.attachment_raws != parsed.attachment_raws:
        return False, "attachment markup changed"
    if expected_segment_texts is not None:
        if segment_texts(readback_parsed) != expected_segment_texts:
            return False, "note text does not match the approved edit"
    else:
        if segment_texts(readback_parsed) != segment_texts(parsed):
            return False, "note text changed during restore"
    return True, ""


def _static_readback_expectations(live: dict, parsed) -> dict[str, Any]:
    return {
        "title": _live_title(live),
        "account": str(live.get("account") or ""),
        "folder": str(live.get("folder") or ""),
        "folder_id": str(live.get("folder_id") or ""),
        "attachment_metadata_digest": attachment_metadata_digest(live.get("attachments")),
        "attachment_count": note_attachment_count(live),
    }


def _execute_attachment_text_update(
    approval_id: str,
    note_id: str,
    spec: dict,
    *,
    db_path: Path,
    client: NotesMCPClient | None,
) -> dict:
    if not get_notes_attachment_edits_enabled():
        raise RuntimeError(
            "Attachment text editing is disabled; no note was changed."
        )
    live = _extract_live_note(notes_get_raw(note_id, client=client), note_id)
    if live.get("password_protected"):
        raise RuntimeError("Locked Apple Notes cannot be edited by automation.")
    if not note_has_attachments(live):
        raise RuntimeError("Note no longer has attachments; proposal blocked.")
    if note_fingerprint(live) != spec.get("base_sha256"):
        raise RuntimeError(
            "Note changed after this proposal was prepared; reject it or "
            "prepare a fresh proposal."
        )
    parsed = _parse_live_attachment_note(live)
    if attachment_raw_digest(parsed) != spec.get("attachment_digest"):
        raise RuntimeError(
            "Attachments changed after this proposal was prepared; proposal blocked."
        )
    if attachment_metadata_digest(live.get("attachments")) != spec.get(
        "attachment_metadata_digest"
    ):
        raise RuntimeError(
            "Attachment metadata changed after this proposal was prepared; proposal blocked."
        )
    before_texts = segment_texts(parsed)
    if before_texts != list(spec.get("segments_before") or []):
        raise RuntimeError(
            "Note text changed after this proposal was prepared; proposal blocked."
        )
    after_texts = [str(text) for text in (spec.get("segments_after") or [])]
    if len(after_texts) != len(before_texts):
        raise RuntimeError("Stored attachment edit is invalid; proposal blocked.")
    attachments_meta = (
        live.get("attachments") if isinstance(live.get("attachments"), list) else []
    )
    count = note_attachment_count(live)
    final_html = render_attachment_body(parsed, after_texts)
    after_parsed = parse_attachment_body(
        final_html,
        title=_live_title(live),
        attachments=attachments_meta,
        attachment_count=count,
    )
    if after_parsed.attachment_raws != parsed.attachment_raws:
        raise RuntimeError("Attachment preservation check failed; proposal blocked.")
    expected_after_texts = segment_texts(after_parsed)
    if expected_after_texts != after_texts:
        # Store canonical text only; reject if rendering changed the text.
        raise RuntimeError("Text preservation check failed; proposal blocked.")

    snapshot_path, _snapshot_hash = _save_note_snapshot(
        db_path, approval_id, spec, live, parsed
    )
    original_html = str(live.get("body_html") or "")
    static_expectations = _static_readback_expectations(live, parsed)

    write_started = False
    try:
        write_started = True
        notes_replace_html(
            note_id,
            final_html,
            expected_attachment_count=count,
            client=client,
        )
        readback = _extract_live_note(notes_get_raw(note_id, client=client), note_id)
        ok, reason = _readback_matches(
            readback,
            original_static=static_expectations,
            parsed=parsed,
            expected_segment_texts=expected_after_texts,
        )
        if not ok:
            raise RuntimeError(reason)
    except Exception as exc:  # noqa: BLE001 - verify and attempt restore
        if not write_started:
            raise
        # Check whether the original is still intact or restore from snapshot.
        try:
            current = _extract_live_note(notes_get_raw(note_id, client=client), note_id)
            intact, _ = _readback_matches(
                current,
                original_static=static_expectations,
                parsed=parsed,
                expected_segment_texts=None,
            )
            if intact:
                _mark_proposal_failed(db_path, approval_id)
                raise RuntimeError(
                    "Apple Note write did not complete and the original note is unchanged. "
                    f"Proposal marked failed; snapshot kept at {snapshot_path.name}."
                ) from exc
            notes_replace_html(
                note_id,
                original_html,
                expected_attachment_count=count,
                client=client,
            )
            restored = _extract_live_note(notes_get_raw(note_id, client=client), note_id)
            restored_ok, restored_reason = _readback_matches(
                restored,
                original_static=static_expectations,
                parsed=parsed,
                expected_segment_texts=None,
            )
            if not restored_ok:
                raise RuntimeError(
                    f"restoration verification failed: {restored_reason}"
                ) from exc
        except Exception as restore_exc:  # noqa: BLE001
            _mark_proposal_failed(db_path, approval_id)
            raise RuntimeError(
                "Apple Note attachment edit failed verification and automatic "
                "restore could not be verified. Proposal marked failed; do not "
                f"edit this note in Notes.app until checking snapshot {snapshot_path.name}."
            ) from restore_exc
        _mark_proposal_failed(db_path, approval_id)
        raise RuntimeError(
            "Apple Note attachment edit failed verification; the original note "
            "was restored and verified. Proposal marked failed. "
            f"Snapshot kept at {snapshot_path.name}."
        ) from exc

    return {"note_id": note_id, "snapshot": snapshot_path.name}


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
        if str(spec.get("mode") or "replace") == "attachment_text":
            outcome_extra.update(
                _execute_attachment_text_update(
                    approval_id,
                    note_id,
                    spec,
                    db_path=db_path,
                    client=client,
                )
            )
        else:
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
