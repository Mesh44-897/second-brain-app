"""Apple Notes service orchestration: MCP sync, staleness, status, retrieval."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any

from backend.config import (
    get_notes_attachment_edits_enabled,
    get_notes_enabled,
    get_notes_mcp_timeout_seconds,
    get_notes_sync_interval_minutes,
)
from backend.db import DEFAULT_DB_PATH, get_connection
from backend.notes_index import (
    EXCLUDED_FOLDERS,
    build_folder_tree,
    get_attachment_text_cache,
    get_mirrored_note,
    get_notes_sync_state,
    hybrid_retrieve_notes,
    init_notes_db,
    list_folder_notes,
    list_recent_notes,
    normalize_folders,
    note_has_attachments,
    save_notes_sync_state,
    sync_notes_keyword_index,
    sync_notes_vector_index,
)
from backend.notes_mcp import (
    NotesMCPClient,
    NotesMCPError,
    notes_export,
    notes_get_texts,
)
from backend.vector_index import (
    DEFAULT_QDRANT_PATH,
    EmbedFn,
    embed_texts_ollama,
)

STALE_SENTINEL = "1970-01-01T00:00:00+00:00"
_SYNC_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_REFRESH_THREAD: threading.Thread | None = None
ATTACHMENT_TEXT_FETCH_BATCH_SIZE = 25


class NotesSyncBusyError(RuntimeError):
    """Raised when another sync holds the lock (only used for diagnostics)."""


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _hydrate_attachment_note_text(
    notes: list[dict],
    *,
    db_path: Path,
    client: NotesMCPClient | None,
) -> tuple[list[dict], list[dict[str, str]]]:
    """Fetch stripped text for changed attachment notes without bulk base64.

    The fast export path skips attachment-note HTML bodies. For unlocked notes
    in normal folders, fetch only notes whose modified timestamp is not yet
    cached, in small batches, and keep only server-extracted text in the
    mirror. No base64 payload crosses MCP or reaches the database.
    """
    cache = get_attachment_text_cache(db_path)
    staged: list[dict] = []
    missing: list[str] = []
    for raw_note in notes:
        if not isinstance(raw_note, dict):
            continue
        note = dict(raw_note)
        note_id = str(note.get("id") or "").strip()
        folder = str(note.get("folder") or "").strip()
        attached = note_has_attachments(note)
        locked = bool(note.get("password_protected"))
        if (
            not note_id
            or locked
            or not attached
            or folder.casefold() in EXCLUDED_FOLDERS
        ):
            staged.append(note)
            continue
        modified = str(note.get("modified") or note.get("modified_at") or "")
        cached = cache.get(note_id)
        if (
            cached
            and modified
            and cached["attachment_text_modified_at"] == modified
        ):
            note["body_html"] = ""
            note["plaintext"] = cached["content"]
            note["_attachment_text_modified_at"] = cached[
                "attachment_text_modified_at"
            ]
            staged.append(note)
            continue
        staged.append(note)
        missing.append(note_id)

    fetched: dict[str, dict] = {}
    errors: list[dict[str, str]] = []
    failed_ids: set[str] = set()
    if missing:
        for start in range(0, len(missing), ATTACHMENT_TEXT_FETCH_BATCH_SIZE):
            batch = missing[start : start + ATTACHMENT_TEXT_FETCH_BATCH_SIZE]
            try:
                response = notes_get_texts(batch, client=client)
            except NotesMCPError as exc:
                for note_id in batch:
                    failed_ids.add(note_id)
                    errors.append(
                        {
                            "note_id": note_id,
                            "error": f"attachment text read error: {exc}",
                        }
                    )
                continue
            except Exception as exc:  # noqa: BLE001 - keep mirror sync resilient
                for note_id in batch:
                    failed_ids.add(note_id)
                    errors.append(
                        {
                            "note_id": note_id,
                            "error": f"attachment text read error: {exc}",
                        }
                    )
                continue
            items = response.get("notes") if isinstance(response, dict) else None
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("id"):
                        fetched[str(item["id"])] = item
            response_errors = (
                response.get("errors") if isinstance(response, dict) else None
            )
            if isinstance(response_errors, list):
                for item in response_errors:
                    if not isinstance(item, dict):
                        continue
                    note_id = str(item.get("note_id") or "").strip()
                    detail = str(item.get("error") or "attachment text read error")
                    if note_id:
                        failed_ids.add(note_id)
                        errors.append({"note_id": note_id, "error": detail})
            for note_id in batch:
                if note_id not in fetched and note_id not in failed_ids:
                    failed_ids.add(note_id)
                    errors.append(
                        {
                            "note_id": note_id,
                            "error": "Apple Notes returned no text record.",
                        }
                    )

    hydrated: list[dict] = []
    missing_set = set(missing)
    for note in staged:
        note_id = str(note.get("id") or "").strip()
        if note_id not in missing_set:
            hydrated.append(note)
            continue
        cached = cache.get(note_id)
        modified = str(note.get("modified") or note.get("modified_at") or "")
        item = fetched.get(note_id)
        if item is None:
            if cached:
                note["body_html"] = ""
                note["plaintext"] = cached["content"]
                note["_attachment_text_modified_at"] = cached[
                    "attachment_text_modified_at"
                ]
            hydrated.append(note)
            continue
        if item.get("password_protected"):
            note["password_protected"] = True
            note["body_html"] = ""
            note["plaintext"] = ""
            hydrated.append(note)
            continue
        if item.get("error"):
            detail = str(item.get("error"))
            if note_id not in failed_ids:
                errors.append({"note_id": note_id, "error": detail})
            if cached:
                note["body_html"] = ""
                note["plaintext"] = cached["content"]
                note["_attachment_text_modified_at"] = cached[
                    "attachment_text_modified_at"
                ]
            hydrated.append(note)
            continue
        text = str(item.get("text") or "")
        if not text:
            text = str(note.get("plaintext") or "").strip()
        note["body_html"] = ""
        note["plaintext"] = text
        if modified:
            note["_attachment_text_modified_at"] = modified
        hydrated.append(note)
    return hydrated, errors


def sync_notes(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
    client: NotesMCPClient | None = None,
) -> dict[str, Any]:
    """Pull notes from MCP and incrementally update SQLite FTS5 and Qdrant."""
    with _SYNC_LOCK:
        try:
            payload = notes_export(client=client)
        except NotesMCPError as exc:
            save_notes_sync_state(
                db_path,
                last_sync_at=get_notes_sync_state(db_path)["last_sync_at"],
                last_error=str(exc),
                accounts=get_notes_sync_state(db_path)["accounts"],
                folders=get_notes_sync_state(db_path)["folders"],
                recently_deleted=get_notes_sync_state(db_path)["recently_deleted"],
                errors=get_notes_sync_state(db_path)["errors"],
                counts=get_notes_sync_state(db_path)["export_counts"],
            )
            raise

        notes = payload.get("notes") if isinstance(payload, dict) else None
        if not isinstance(notes, list):
            error = "Apple Notes MCP export returned an invalid payload."
            save_notes_sync_state(db_path, last_sync_at=None, last_error=error)
            raise NotesMCPError(error)

        notes, attachment_text_errors = _hydrate_attachment_note_text(
            notes,
            db_path=db_path,
            client=client,
        )

        accounts = payload.get("accounts") if isinstance(payload.get("accounts"), list) else []
        folders = payload.get("folders") if isinstance(payload.get("folders"), list) else []
        normalized_folders = normalize_folders(folders, accounts)
        kw_stats = sync_notes_keyword_index(
            notes,
            db_path=db_path,
            folders=normalized_folders,
            accounts=accounts,
        )
        vector_stats: dict[str, Any] = {}
        vector_error = ""
        try:
            vector_stats = sync_notes_vector_index(
                db_path=db_path,
                qdrant_path=qdrant_path,
                embed_fn=embed_fn,
            )
        except Exception as exc:  # noqa: BLE001 - keep FTS mirror working offline
            vector_error = f"Apple Notes semantic index error: {exc}"

        export_errors = payload.get("errors") if isinstance(payload.get("errors"), list) else []
        errors = list(export_errors) + list(attachment_text_errors)
        if vector_error:
            errors.append({"note_id": "", "error": vector_error})

        now_iso = datetime.now(timezone.utc).isoformat()
        recently_deleted = (
            payload.get("recently_deleted")
            if isinstance(payload.get("recently_deleted"), list)
            else []
        )
        export_counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
        counts = {
            "total_notes": int(export_counts.get("notes", kw_stats["total_mirrored"]) or 0),
            "indexed_notes": kw_stats["indexed_count"],
            "locked_notes": kw_stats["locked_count"],
            "attachment_notes": kw_stats["attachment_notes_count"],
            "attachments": kw_stats["attachment_count"],
            "accounts": len(accounts)
            if accounts
            else int(export_counts.get("accounts", 0) or 0),
            "folders": len(folders)
            if folders
            else int(export_counts.get("folders", 0) or 0),
        }
        save_notes_sync_state(
            db_path,
            last_sync_at=now_iso,
            last_error="",
            accounts=accounts,
            folders=normalized_folders,
            recently_deleted=recently_deleted,
            errors=errors,
            counts=counts,
        )
        return {
            "status": "ok",
            "last_sync_at": now_iso,
            "stats": {
                **kw_stats,
                "vector": vector_stats,
            },
            "counts": counts,
            "errors": errors,
            "warning": vector_error or None,
        }


def mark_notes_stale(db_path: Path = DEFAULT_DB_PATH) -> None:
    init_notes_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id FROM notes_sync_state WHERE id = 1"
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE notes_sync_state SET last_sync_at = ? WHERE id = 1",
                (STALE_SENTINEL,),
            )
        else:
            conn.execute(
                """
                INSERT INTO notes_sync_state (id, last_sync_at, last_error)
                VALUES (1, ?, '')
                """,
                (STALE_SENTINEL,),
            )


def notes_are_stale(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    max_age_seconds: int | None = None,
) -> bool:
    state = get_notes_sync_state(db_path)
    last_sync = _parse_iso(state.get("last_sync_at"))
    if last_sync is None:
        return True
    interval = get_notes_sync_interval_minutes()
    threshold = (
        int(max_age_seconds) if max_age_seconds is not None else interval * 60
    )
    age = (datetime.now(timezone.utc) - last_sync).total_seconds()
    return age >= max(0, threshold)


def ensure_notes_fresh(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
    max_age_seconds: int | None = None,
    client: NotesMCPClient | None = None,
) -> dict[str, Any]:
    if not get_notes_enabled():
        return {"status": "disabled"}
    if not notes_are_stale(db_path, max_age_seconds=max_age_seconds):
        return {"status": "fresh"}
    try:
        result = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=embed_fn,
            client=client,
        )
        result["status"] = "synced"
        return result
    except NotesMCPError as exc:
        return {"status": "error", "error": str(exc)}


def request_notes_refresh(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
    client: NotesMCPClient | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Start one background sync if needed and return without waiting."""
    global _REFRESH_THREAD
    if not get_notes_enabled():
        return {"status": "disabled"}
    if not force and not notes_are_stale(db_path):
        return {"status": "fresh"}
    with _REFRESH_LOCK:
        existing = _REFRESH_THREAD
        if existing is not None and existing.is_alive():
            return {"status": "refreshing"}
        # If an explicit refresh or old scheduler sync holds the lock, do not
        # stack another sync or make chat wait for it.
        if _SYNC_LOCK.locked():
            return {"status": "refreshing"}

        def _runner() -> None:
            global _REFRESH_THREAD
            try:
                sync_notes(
                    db_path=db_path,
                    qdrant_path=qdrant_path,
                    embed_fn=embed_fn,
                    client=client,
                )
            except Exception:  # noqa: BLE001 - background sync must stay isolated
                pass
            finally:
                with _REFRESH_LOCK:
                    if _REFRESH_THREAD is threading.current_thread():
                        _REFRESH_THREAD = None

        thread = threading.Thread(
            target=_runner,
            name="second-brain-notes-refresh",
            daemon=True,
        )
        _REFRESH_THREAD = thread
        thread.start()
    return {"status": "refreshing"}


def notes_refresh_in_progress() -> bool:
    with _REFRESH_LOCK:
        thread = _REFRESH_THREAD
        return bool(thread is not None and thread.is_alive())


def wait_for_notes_refresh(timeout: float = 10.0) -> bool:
    """Wait for any in-flight background refresh to finish (tests/ops)."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        with _REFRESH_LOCK:
            thread = _REFRESH_THREAD
        if thread is None or not thread.is_alive():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        thread.join(min(0.1, remaining))


def get_notes_status(
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    state = get_notes_sync_state(db_path)
    state["folders"] = normalize_folders(state["folders"], state["accounts"])
    mirror = state["mirror_counts"]
    export_counts = state["export_counts"]
    counts = {
        "total_notes": int(
            export_counts.get("total_notes", export_counts.get("notes", mirror["total"]))
            or 0
        ),
        "indexed_notes": mirror["indexed_count"],
        "locked_notes": mirror["locked_count"],
        "attachment_notes": mirror["attachment_notes_count"],
        "attachments": mirror["attachment_count"],
        "accounts": len(state["accounts"]),
        "folders": len(state["folders"]),
    }
    last_sync_at = state["last_sync_at"]
    last_error = state["last_error"]
    return {
        "enabled": get_notes_enabled(),
        "available": bool(last_sync_at) and not last_error,
        "last_sync_at": last_sync_at,
        "last_error": last_error,
        "stale": notes_are_stale(db_path) if last_sync_at else True,
        "sync_interval_minutes": get_notes_sync_interval_minutes(),
        "accounts": state["accounts"],
        "folders": state["folders"],
        "folder_tree": build_folder_tree(state["folders"], state["accounts"]),
        "recently_deleted": state["recently_deleted"],
        "errors": state["errors"],
        "counts": counts,
        "attachment_edits_enabled": get_notes_attachment_edits_enabled(),
    }


def recent_notes(
    *,
    limit: int = 20,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    return list_recent_notes(limit=limit, db_path=db_path)


def get_note_detail(
    note_id: str,
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict | None:
    return get_mirrored_note(note_id, db_path=db_path)


def notes_for_folder(
    *,
    account_id: str = "",
    account: str = "",
    folder_id: str = "",
    limit: int = 300,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    return list_folder_notes(
        account_id=account_id,
        account=account,
        folder_id=folder_id,
        limit=limit,
        db_path=db_path,
    )


def get_folder_path(
    *,
    account_id: str = "",
    account: str = "",
    folder_id: str = "",
    db_path: Path = DEFAULT_DB_PATH,
) -> str:
    state = get_notes_sync_state(db_path)
    folders = normalize_folders(state["folders"], state["accounts"])
    clean_avatar = account_id.strip()
    clean_account = account.strip()
    for folder in folders:
        if folder_id and folder.get("folder_id") != folder_id:
            continue
        if clean_avatar and folder.get("account_id") != clean_avatar:
            continue
        if clean_account and folder.get("account") != clean_account:
            continue
        return str(folder.get("path") or "")
    return ""


def resolve_note_folder(
    *,
    folder: str = "",
    account: str = "",
    folder_id: str = "",
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, str]:
    """Resolve a chat-supplied folder name/path against the synced mirror.

    Matching is defensive: exact folder IDs win, then full paths, then folder
    names within the optional account. Ambiguous matches and excluded system
    folders are refused before any proposal is stored.
    """
    state = get_notes_sync_state(db_path)
    folders = normalize_folders(state["folders"], state["accounts"])
    accounts_by_id = {
        str(item.get("id") or ""): str(item.get("name") or "")
        for item in state.get("accounts") or []
        if isinstance(item, dict)
    }
    for item in folders:
        if not item.get("account") and item.get("account_id"):
            item["account"] = accounts_by_id.get(str(item.get("account_id")), "")

    clean_folder = (folder or "").strip().replace("\\", "/")
    clean_account = (account or "").strip().casefold()
    clean_folder_id = (folder_id or "").strip()
    if not clean_folder and not clean_folder_id:
        raise ValueError("Apple Notes folder is required.")

    normalized_path = ""
    if clean_folder:
        normalized_path = (
            clean_folder if clean_folder.startswith("/") else f"/{clean_folder}"
        )
        normalized_path = normalized_path.rstrip("/") or "/"
    normalized_path_cf = normalized_path.casefold()
    folder_name_cf = clean_folder.strip("/").casefold()

    def account_matches(item: dict) -> bool:
        if not clean_account:
            return True
        return clean_account in {
            str(item.get("account") or "").strip().casefold(),
            str(item.get("account_id") or "").strip().casefold(),
        }

    scored: list[tuple[int, dict]] = []
    for item in folders:
        if not account_matches(item):
            continue
        item_id = str(item.get("folder_id") or item.get("id") or "")
        item_path = str(item.get("path") or "")
        item_name = str(item.get("name") or item.get("folder") or "")
        score = 0
        if clean_folder_id and item_id == clean_folder_id:
            score = max(score, 100)
        if clean_folder:
            if item_path.casefold() == normalized_path_cf:
                score = max(score, 80)
            if "/" not in clean_folder and item_name.casefold() == folder_name_cf:
                score = max(score, 60)
        if score:
            scored.append((score, item))

    if not scored:
        target = clean_folder or clean_folder_id
        raise ValueError(f"Apple Notes folder not found in synced mirror: {target}")

    best_score = max(score for score, _ in scored)
    best = [item for score, item in scored if score == best_score]
    if len(best) > 1:
        matches = ", ".join(
            sorted(
                {
                    f"{item.get('account') or ''} {item.get('path') or item.get('name') or ''}".strip()
                    for item in best
                }
            )
        )
        raise ValueError(
            "Apple Notes folder is ambiguous; specify the account and folder path"
            + (f" (matches: {matches})" if matches else "")
            + "."
        )

    item = best[0]
    folder_name = str(item.get("name") or item.get("folder") or "")
    folder_path = str(item.get("path") or (f"/{folder_name}" if folder_name else ""))
    path_parts = {
        part.strip().casefold()
        for part in folder_path.split("/")
        if part.strip()
    }
    if (
        folder_name.strip().casefold() in EXCLUDED_FOLDERS
        or path_parts.intersection(EXCLUDED_FOLDERS)
    ):
        raise ValueError(f"Apple Notes folder is not writable: {folder_name}")
    resolved_account = str(item.get("account") or "").strip()
    if not resolved_account:
        raise ValueError("Apple Notes folder has no account in the synced mirror.")
    return {
        "account": resolved_account,
        "account_id": str(item.get("account_id") or ""),
        "folder": folder_name,
        "folder_id": str(item.get("folder_id") or item.get("id") or ""),
        "folder_path": folder_path,
    }


def retrieve_notes(
    query: str,
    *,
    limit: int = 5,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
    refresh_if_stale: bool = True,
    client: NotesMCPClient | None = None,
) -> tuple[list[dict], str | None]:
    if not get_notes_enabled():
        return [], None
    warning: str | None = None
    if refresh_if_stale:
        refresh_result = request_notes_refresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=embed_fn,
            client=client,
        )
        if refresh_result.get("status") == "refreshing":
            warning = (
                "Apple Notes mirror is stale. Refreshing in the background; "
                "this answer uses the existing local mirror."
            )
        elif refresh_result.get("status") == "error":
            warning = str(refresh_result.get("error") or "Apple Notes refresh failed.")
        elif refresh_result.get("warning"):
            warning = str(refresh_result["warning"])
    results = hybrid_retrieve_notes(
        query,
        limit=limit,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=embed_fn,
    )
    return results, warning


def _scheduler_loop(
    stop_event: threading.Event,
    db_path: Path,
    qdrant_path: Path,
    interval_minutes: int,
) -> None:
    if get_notes_enabled():
        request_notes_refresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            force=True,
        )
    while not stop_event.wait(max(60, interval_minutes * 60)):
        if stop_event.is_set():
            break
        if not get_notes_enabled():
            continue
        request_notes_refresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            force=True,
        )


def start_notes_sync_thread(
    stop_event: threading.Event,
    *,
    db_path: Path,
    qdrant_path: Path,
) -> threading.Thread:
    interval = get_notes_sync_interval_minutes()
    thread = threading.Thread(
        target=_scheduler_loop,
        args=(stop_event, db_path, qdrant_path, interval),
        name="second-brain-notes-sync",
        daemon=True,
    )
    thread.start()
    return thread


def notes_mcp_timeout() -> float:
    return get_notes_mcp_timeout_seconds()
