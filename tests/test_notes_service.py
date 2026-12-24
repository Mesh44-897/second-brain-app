from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

from backend.notes_mcp import NotesMCPClient, NotesMCPError
from backend.notes_service import (
    ensure_notes_fresh,
    get_notes_status,
    mark_notes_stale,
    notes_are_stale,
    recent_notes,
    retrieve_notes,
    sync_notes,
)
from tests.fake_notes_mcp import (
    make_folder,
    make_note,
    make_state,
    read_state,
    write_state,
)

ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = ROOT / "tests" / "fake_notes_mcp.py"


def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [
        [1.0, 0.0] if "garden" in text.lower() or "sheep" in text.lower() else [0.0, 1.0]
        for text in texts
    ]


def _seed(state_path: Path) -> None:
    accounts = [
        {"name": "iCloud", "id": "acct-icloud"},
        {"name": "Google", "id": "acct-google"},
    ]
    folders = [
        make_folder("iCloud", "Notes", folder_id="folder-notes", account_id="acct-icloud"),
        make_folder("iCloud", "Recently Deleted", folder_id="folder-deleted", account_id="acct-icloud"),
        make_folder("Google", "Work", folder_id="folder-work", account_id="acct-google"),
    ]
    notes = [
        make_note(
            "iCloud",
            "Notes",
            "Garden Plans",
            note_id="note-garden",
            body_html="<h1>Garden Plans</h1><div>Use sheep wool insulation.</div>",
            plaintext="Garden Plans\nUse sheep wool insulation.",
            modified="2026-12-21T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "iCloud",
            "Notes",
            "Locked Diary",
            note_id="note-locked",
            password_protected=True,
            modified="2026-12-22T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "Google",
            "Work",
            "Supplier List",
            note_id="note-supplier",
            body_html="<h1>Supplier List</h1><div>Oak timber merchant Coventry.</div>",
            plaintext="Supplier List\nOak timber merchant Coventry.",
            modified="2026-12-20T10:00:00Z",
            account_id="acct-google",
            folder_id="folder-work",
        ),
        make_note(
            "iCloud",
            "Recently Deleted",
            "Old Draft",
            note_id="note-deleted",
            body_html="<p>old deleted text</p>",
            plaintext="old deleted text",
            account_id="acct-icloud",
            folder_id="folder-deleted",
        ),
    ]
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))


def _command(state_path: Path) -> str:
    return shlex.join([sys.executable, str(FAKE_SERVER), "--state", str(state_path)])


def test_sync_status_recent_and_retrieval_with_fake_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"

    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        result = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert result["status"] == "ok"
        assert result["counts"]["total_notes"] == 4
        assert result["counts"]["indexed_notes"] == 2
        assert result["counts"]["locked_notes"] == 1
        assert result["counts"]["attachment_notes"] == 0
        assert result["counts"]["accounts"] == 2
        assert result["counts"]["folders"] == 3
        assert result["stats"]["total_mirrored"] == 3
        assert result["stats"]["skipped_deleted_folder"] == 1
        assert result["stats"]["vector"]["indexed_chunks"] >= 2
        assert result["errors"] == []

        status = get_notes_status(db_path=db_path)
        assert status["enabled"] is True
        assert status["available"] is True
        assert status["last_error"] == ""
        assert status["last_sync_at"] is not None
        assert status["stale"] is False
        assert status["counts"]["total_notes"] == 4
        assert status["counts"]["indexed_notes"] == 2
        assert status["counts"]["locked_notes"] == 1
        assert len(status["accounts"]) == 2
        assert len(status["folders"]) == 3
        assert len(status["recently_deleted"]) == 1

        recent = recent_notes(limit=1, db_path=db_path)
        assert len(recent) == 1
        assert recent[0]["title"] == "Garden Plans"

        results, warning = retrieve_notes(
            "sheep wool insulation",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=False,
            client=client,
        )
        assert warning is None
        assert results and results[0]["note_id"] == "note-garden"

        # Incremental sync: second call has no changed notes and no new embeddings.
        second = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert second["stats"]["indexed_notes"] == 0
        assert second["stats"]["unchanged_notes"] == 3
        assert second["stats"]["vector"]["embedded_chunks"] == 0

        # A fresh mirror does not call MCP again for ensure_notes_fresh.
        fresh = ensure_notes_fresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert fresh == {"status": "fresh"}

        mark_notes_stale(db_path)
        assert notes_are_stale(db_path) is True
        synced = ensure_notes_fresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert synced["status"] == "synced"
        assert notes_are_stale(db_path) is False

        # Notes-scoped retrieval refreshes a stale mirror before searching.
        mark_notes_stale(db_path)
        results_after_refresh, warning_after_refresh = retrieve_notes(
            "oak timber supplier",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=True,
            client=client,
        )
        assert warning_after_refresh is None
        assert results_after_refresh
        assert notes_are_stale(db_path) is False
    finally:
        client.close()


def test_sync_failure_records_error_and_keeps_backend_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    state_path = tmp_path / "state.json"
    _seed(state_path)
    state = read_state(state_path)
    state["error_tool"] = "export_notes"
    state["error_message"] = "Not authorized to send Apple events to Notes."
    write_state(state_path, state)

    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(NotesMCPError, match="Not authorized"):
            sync_notes(
                db_path=db_path,
                qdrant_path=qdrant_path,
                embed_fn=_fake_embed,
                client=client,
            )

        status = get_notes_status(db_path=db_path)
        assert status["enabled"] is True
        assert status["available"] is False
        assert "Not authorized" in status["last_error"]
        assert status["last_sync_at"] is None

        failed = ensure_notes_fresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert failed["status"] == "error"
        assert "Not authorized" in failed["error"]
        # Retrieval while MCP is failing degrades gracefully to the empty mirror.
        results, warning = retrieve_notes(
            "garden",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=True,
            client=client,
        )
        assert results == []
        assert warning and "Not authorized" in warning

        state = read_state(state_path)
        state["error_tool"] = None
        write_state(state_path, state)
        recovered = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert recovered["status"] == "ok"
        status_after = get_notes_status(db_path=db_path)
        assert status_after["available"] is True
        assert status_after["last_error"] == ""
    finally:
        client.close()


def test_sync_records_vector_embedding_error_but_keeps_keyword_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        def failing_embed(_texts: list[str]) -> list[list[float]]:
            raise RuntimeError("embedding service offline")

        result = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=failing_embed,
            client=client,
        )
        assert result["status"] == "ok"
        assert "embedding service offline" in (result["warning"] or "")
        assert any(
            "semantic index error" in str(err.get("error", ""))
            for err in result["errors"]
        )
        status = get_notes_status(db_path=db_path)
        assert status["last_error"] == ""
        assert status["counts"]["indexed_notes"] == 2
        results, _warning = retrieve_notes(
            "sheep wool",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=failing_embed,
            refresh_if_stale=False,
            client=client,
        )
        assert results and results[0]["note_id"] == "note-garden"
    finally:
        client.close()


def test_ensure_fresh_disabled_returns_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "0")
    assert (
        ensure_notes_fresh(
            db_path=tmp_path / "app.db",
            qdrant_path=tmp_path / "qdrant",
        )
        == {"status": "disabled"}
    )
