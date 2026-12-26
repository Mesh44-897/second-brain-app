from __future__ import annotations

from pathlib import Path

from backend.db import get_connection
from backend.notes_index import (
    EXCLUDED_FOLDERS,
    get_mirrored_note,
    get_notes_sync_state,
    hybrid_retrieve_notes,
    init_notes_db,
    list_recent_notes,
    note_fingerprint,
    note_has_attachments,
    save_notes_sync_state,
    search_notes_keyword_chunks,
    search_notes_vector_chunks,
    sync_notes_keyword_index,
    sync_notes_vector_index,
)
from backend.notes_service import (
    mark_notes_stale,
    notes_are_stale,
)


def _base_notes() -> list[dict]:
    return [
        {
            "id": "note-garden",
            "account": "iCloud",
            "account_id": "acct-icloud",
            "folder": "Notes",
            "folder_id": "folder-notes",
            "title": "Garden Plans",
            "created": "2026-12-01T09:00:00Z",
            "modified": "2026-12-21T10:00:00Z",
            "password_protected": False,
            "shared": False,
            "body_html": (
                "<h1>Garden Plans</h1>"
                "<p>Use sheep wool insulation on the south wall.</p>"
                "<ul><li class='checked'>Order sheathing</li></ul>"
            ),
            "plaintext": "Garden Plans\nUse sheep wool insulation.",
            "attachments": [],
            "attachment_count": 0,
            "has_attachments": False,
            "error": "",
        },
        {
            "id": "note-locked",
            "account": "iCloud",
            "account_id": "acct-icloud",
            "folder": "Notes",
            "folder_id": "folder-notes",
            "title": "Locked Diary",
            "created": "2026-12-01T09:00:00Z",
            "modified": "2026-12-22T10:00:00Z",
            "password_protected": True,
            "shared": False,
            "body_html": "<h1>Locked Diary</h1><p>secret code phrase</p>",
            "plaintext": "secret code phrase",
            "attachments": [],
            "attachment_count": 0,
            "has_attachments": False,
            "error": "",
        },
        {
            "id": "note-photo",
            "account": "Google",
            "account_id": "acct-google",
            "folder": "Work",
            "folder_id": "folder-work",
            "title": "Photo Note",
            "created": "2026-12-01T09:00:00Z",
            "modified": "2026-12-22T11:00:00Z",
            "password_protected": False,
            "shared": False,
            "body_html": (
                "<h1>Photo Note</h1><p>Oak gate measurement 900mm</p>"
                '<img src="data:image/png;base64,AAAA">'
            ),
            "plaintext": "Photo Note\nOak gate measurement 900mm",
            "attachments": [{"name": "gate.png", "id": "att-1"}],
            "attachment_count": 1,
            "has_attachments": True,
            "error": "",
        },
        {
            "id": "note-deleted",
            "account": "iCloud",
            "account_id": "acct-icloud",
            "folder": "Recently Deleted",
            "folder_id": "folder-deleted",
            "title": "Old Draft",
            "created": "2026-12-01T09:00:00Z",
            "modified": "2026-12-20T10:00:00Z",
            "password_protected": False,
            "shared": False,
            "body_html": "<p>old draft deleted content</p>",
            "plaintext": "old draft deleted content",
            "attachments": [],
            "attachment_count": 0,
            "has_attachments": False,
            "error": "",
        },
        {
            "id": "note-trash",
            "account": "iCloud",
            "account_id": "acct-icloud",
            "folder": "Second Brain Trash",
            "folder_id": "folder-trash",
            "title": "Trash Draft",
            "created": "2026-12-01T09:00:00Z",
            "modified": "2026-12-20T10:00:00Z",
            "password_protected": False,
            "shared": False,
            "body_html": "<p>trash removed content</p>",
            "plaintext": "trash removed content",
            "attachments": [],
            "attachment_count": 0,
            "has_attachments": False,
            "error": "",
        },
        {
            "id": "note-supplier",
            "account": "Google",
            "account_id": "acct-google",
            "folder": "Work",
            "folder_id": "folder-work",
            "title": "Supplier List",
            "created": "2026-12-01T09:00:00Z",
            "modified": "2026-12-20T09:00:00Z",
            "password_protected": False,
            "shared": False,
            "body_html": "<h1>Supplier List</h1><p>Oak timber merchant Coventry</p>",
            "plaintext": "Supplier List\nOak timber merchant Coventry",
            "attachments": [],
            "attachment_count": 0,
            "has_attachments": False,
            "error": "",
        },
    ]


def _fake_embed(texts: list[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for text in texts:
        lowered = text.lower()
        if "garden" in lowered or "sheep" in lowered or "insulation" in lowered:
            vectors.append([1.0, 0.0, 0.0])
        elif "supplier" in lowered or "timber" in lowered:
            vectors.append([0.0, 1.0, 0.0])
        elif "oak gate" in lowered or "900mm" in lowered:
            vectors.append([0.0, 0.0, 1.0])
        else:
            vectors.append([0.4, 0.4, 0.2])
    return vectors


def test_keyword_sync_incremental_locked_attachments_and_removal(tmp_path: Path) -> None:
    db_path = tmp_path / "notes.db"
    init_notes_db(db_path)
    notes = _base_notes()

    first = sync_notes_keyword_index(notes, db_path=db_path)
    assert first["indexed_notes"] == 4
    assert first["unchanged_notes"] == 0
    assert first["removed_notes"] == 0
    assert first["skipped_deleted_folder"] == 2
    assert first["total_mirrored"] == 4
    assert first["indexed_count"] == 3
    assert first["locked_count"] == 1
    assert first["attachment_notes_count"] == 1
    assert first["attachment_count"] == 1
    assert EXCLUDED_FOLDERS == {"recently deleted", "second brain trash"}

    with get_connection(db_path) as conn:
        locked_row = conn.execute(
            "SELECT content, locked FROM notes WHERE id = 'note-locked'"
        ).fetchone()
        assert locked_row["locked"] == 1
        assert locked_row["content"] == ""
        locked_fts = conn.execute(
            "SELECT COUNT(*) AS n FROM notes_fts WHERE note_id = 'note-locked'"
        ).fetchone()
        assert locked_fts["n"] == 0
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM notes WHERE id IN ('note-deleted', 'note-trash')"
            ).fetchone()["n"]
            == 0
        )

    hits = search_notes_keyword_chunks("sheep wool", db_path=db_path)
    assert hits and hits[0]["note_id"] == "note-garden"
    assert "sheep wool" in hits[0]["content"]
    assert search_notes_keyword_chunks("secret", db_path=db_path) == []
    assert search_notes_keyword_chunks("old deleted", db_path=db_path) == []

    photo_hits = search_notes_keyword_chunks("900mm", db_path=db_path)
    assert photo_hits and photo_hits[0]["note_id"] == "note-photo"
    assert photo_hits[0]["has_attachments"] is True
    assert photo_hits[0]["attachment_count"] == 1

    checklist_hits = search_notes_keyword_chunks("sheathing", db_path=db_path)
    assert checklist_hits and "Order sheathing" in checklist_hits[0]["content"]

    second = sync_notes_keyword_index(notes, db_path=db_path)
    assert second["indexed_notes"] == 0
    assert second["unchanged_notes"] == 4
    assert second["removed_notes"] == 0

    edited = [dict(note) for note in notes]
    for note in edited:
        if note["id"] == "note-garden":
            note["modified"] = "2026-12-23T10:00:00Z"
            note["body_html"] = (
                "<h1>Garden Plans</h1><p>Switch to lavender and hemp insulation.</p>"
            )
    third = sync_notes_keyword_index(edited, db_path=db_path)
    assert third["indexed_notes"] == 1
    assert third["unchanged_notes"] == 3
    assert search_notes_keyword_chunks("lavender", db_path=db_path)
    assert search_notes_keyword_chunks("sheep", db_path=db_path) == []

    without_supplier = [note for note in edited if note["id"] != "note-supplier"]
    fourth = sync_notes_keyword_index(without_supplier, db_path=db_path)
    assert fourth["removed_notes"] == 1
    assert fourth["total_mirrored"] == 3
    assert search_notes_keyword_chunks("merchant", db_path=db_path) == []

    # Moving an unlocked note into Recently Deleted removes it from the mirror.
    moved = [dict(note) for note in without_supplier]
    for note in moved:
        if note["id"] == "note-photo":
            note["folder"] = "Recently Deleted"
    fifth = sync_notes_keyword_index(moved, db_path=db_path)
    assert fifth["removed_notes"] == 1
    assert search_notes_keyword_chunks("900mm", db_path=db_path) == []


def test_recent_notes_order_flags_and_limit(tmp_path: Path) -> None:
    db_path = tmp_path / "notes.db"
    init_notes_db(db_path)
    sync_notes_keyword_index(_base_notes(), db_path=db_path)

    recent = list_recent_notes(limit=10, db_path=db_path)
    assert [item["title"] for item in recent] == [
        "Photo Note",
        "Garden Plans",
        "Supplier List",
    ]
    assert recent[0]["has_attachments"] is True
    assert recent[0]["attachment_count"] == 1
    assert recent[1]["has_attachments"] is False
    assert "sheep wool" in recent[1]["excerpt"]

    limited = list_recent_notes(limit=1, db_path=db_path)
    assert len(limited) == 1
    assert limited[0]["title"] == "Photo Note"


def test_vector_sync_incremental_and_hybrid_retrieval(tmp_path: Path) -> None:
    db_path = tmp_path / "notes.db"
    qdrant_path = tmp_path / "qdrant"
    init_notes_db(db_path)
    notes = _base_notes()
    sync_notes_keyword_index(notes, db_path=db_path)

    first = sync_notes_vector_index(
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_fake_embed,
    )
    assert first["indexed_chunks"] >= 3
    assert first["embedded_chunks"] == first["indexed_chunks"]
    assert first["removed_chunks"] == 0

    second = sync_notes_vector_index(
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_fake_embed,
    )
    assert second["indexed_chunks"] == first["indexed_chunks"]
    assert second["embedded_chunks"] == 0
    assert second["removed_chunks"] == 0

    vector_hits = search_notes_vector_chunks(
        "garden insulation",
        limit=5,
        qdrant_path=qdrant_path,
        embed_fn=_fake_embed,
    )
    assert vector_hits
    assert vector_hits[0]["note_id"] == "note-garden"
    assert vector_hits[0]["content"]

    hybrid = hybrid_retrieve_notes(
        "garden sheep wool insulation",
        limit=5,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_fake_embed,
    )
    assert hybrid
    assert hybrid[0]["note_id"] == "note-garden"
    assert hybrid[0]["matched_by"]
    assert "rrf_score" in hybrid[0]
    assert hybrid[0]["has_attachments"] is False
    assert all(item["note_id"] != "note-locked" for item in hybrid)
    assert all(item["note_id"] not in ("note-deleted", "note-trash") for item in hybrid)

    limited = hybrid_retrieve_notes(
        "garden sheep wool insulation",
        limit=1,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_fake_embed,
    )
    assert len(limited) == 1

    # Removing a note from SQLite and resyncing vectors deletes stale points.
    without_photo = [note for note in notes if note["id"] != "note-photo"]
    sync_notes_keyword_index(without_photo, db_path=db_path)
    third = sync_notes_vector_index(
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_fake_embed,
    )
    assert third["removed_chunks"] >= 1
    assert third["embedded_chunks"] == 0


def test_vector_embedding_failure_falls_back_to_keyword(tmp_path: Path) -> None:
    db_path = tmp_path / "notes.db"
    qdrant_path = tmp_path / "qdrant"
    init_notes_db(db_path)
    sync_notes_keyword_index(_base_notes(), db_path=db_path)

    def failing_embed(_texts: list[str]) -> list[list[float]]:
        raise RuntimeError("Ollama embeddings unavailable")

    results = hybrid_retrieve_notes(
        "sheep wool",
        limit=5,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=failing_embed,
    )
    assert results and results[0]["note_id"] == "note-garden"
    assert results[0]["matched_by"] == ["keyword"]


def test_sync_state_staleness_and_helpers(tmp_path: Path) -> None:
    db_path = tmp_path / "notes.db"
    init_notes_db(db_path)

    assert notes_are_stale(db_path=db_path) is True
    assert get_notes_sync_state(db_path=db_path)["last_sync_at"] is None

    save_notes_sync_state(
        db_path,
        last_sync_at="2026-12-24T10:00:00+00:00",
        accounts=[{"name": "iCloud", "id": "acct-icloud"}],
        folders=[{"name": "Notes", "note_count": 1}],
        counts={"total_notes": 4, "indexed_notes": 3},
    )
    state = get_notes_sync_state(db_path=db_path)
    assert state["last_error"] == ""
    assert state["accounts"][0]["name"] == "iCloud"
    assert state["export_counts"]["total_notes"] == 4
    assert state["mirror_counts"]["total"] == 0
    assert notes_are_stale(db_path=db_path, max_age_seconds=60) is True

    mark_notes_stale(db_path)
    assert get_notes_sync_state(db_path)["last_sync_at"] == "1970-01-01T00:00:00+00:00"
    assert notes_are_stale(db_path, max_age_seconds=60) is True


def test_get_mirrored_note_exposes_body_and_hides_locked_or_deleted_notes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "app.db"
    sync_notes_keyword_index(_base_notes(), db_path=db_path)

    note = get_mirrored_note("note-garden", db_path=db_path)
    assert note is not None
    assert note["title"] == "Garden Plans"
    assert note["body"] == "Use sheep wool insulation on the south wall.\n[x] Order sheathing"
    assert note["content"].startswith("# Garden Plans")
    assert note["has_attachments"] is False
    assert get_mirrored_note("note-locked", db_path=db_path) is None
    assert get_mirrored_note("note-deleted", db_path=db_path) is None
    assert get_mirrored_note("note-trash", db_path=db_path) is None
    assert get_mirrored_note("missing-note", db_path=db_path) is None


def test_note_fingerprint_changes_with_content_and_attachments() -> None:
    note = _base_notes()[0]
    fingerprint = note_fingerprint(note)
    assert note_fingerprint(dict(note)) == fingerprint
    assert note_fingerprint({**note, "title": "Renamed"}) != fingerprint
    assert note_fingerprint({**note, "body_html": "<p>Changed</p>"}) != fingerprint
    assert note_fingerprint({**note, "modified": "2026-12-24T00:00:00Z"}) != fingerprint
    assert note_fingerprint({**note, "attachments": [{"name": "x.png"}]}) != fingerprint
    assert note_has_attachments({"has_attachments": True}) is True
    assert note_has_attachments({"attachment_count": 2}) is True
    assert note_has_attachments({"has_attachments": False, "attachments": []}) is False
