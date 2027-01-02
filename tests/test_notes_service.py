from __future__ import annotations

import shlex
import sys
import threading
import time
from pathlib import Path

import pytest

from backend import notes_service
from backend.notes_index import get_mirrored_note
from backend.notes_mcp import NotesMCPClient, NotesMCPError
from backend.notes_service import (
    ensure_notes_fresh,
    get_notes_status,
    mark_notes_stale,
    notes_are_stale,
    notes_refresh_in_progress,
    recent_notes,
    request_notes_refresh,
    resolve_note_folder,
    retrieve_notes,
    sync_notes,
    wait_for_notes_refresh,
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


@pytest.fixture(autouse=True)
def _drain_background_refresh():
    wait_for_notes_refresh(timeout=10)
    yield
    wait_for_notes_refresh(timeout=10)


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

        # Notes-scoped retrieval answers from the existing mirror immediately
        # and kicks off one background refresh instead of blocking chat.
        mark_notes_stale(db_path)
        results_after_refresh, warning_after_refresh = retrieve_notes(
            "oak timber supplier",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=True,
            client=client,
        )
        assert warning_after_refresh
        assert "background" in warning_after_refresh.lower()
        assert results_after_refresh
        assert wait_for_notes_refresh(timeout=10)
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
        # Retrieval while MCP is failing degrades gracefully to the empty
        # mirror and records the background refresh failure.
        results, warning = retrieve_notes(
            "garden",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=True,
            client=client,
        )
        assert results == []
        assert warning and "background" in warning.lower()
        assert wait_for_notes_refresh(timeout=10)
        failed_status = get_notes_status(db_path=db_path)
        assert "Not authorized" in failed_status["last_error"]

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


def test_attachment_note_table_text_is_hydrated_and_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    state_path = tmp_path / "state.json"
    accounts = [{"name": "iCloud", "id": "acct-icloud"}]
    folders = [
        make_folder(
            "iCloud",
            "Files",
            folder_id="folder-files",
            account_id="acct-icloud",
        ),
        make_folder(
            "iCloud",
            "Recently Deleted",
            folder_id="folder-deleted",
            account_id="acct-icloud",
        ),
    ]

    def table_html(reference: str) -> str:
        return (
            "<h1>MS-Files</h1>"
            "<table><tbody>"
            "<tr><td><div>Company</div></td><td><div>Reference</div></td></tr>"
            f"<tr><td><div>(Aegon)</div><div>{reference}</div></td>"
            "<td><div>Checked</div></td></tr>"
            "</tbody></table>"
            '<img src="data:image/png;base64,AAAA">'
        )

    notes = [
        make_note(
            "iCloud",
            "Files",
            "MS-Files",
            note_id="note-files",
            body_html=table_html("40095877"),
            plaintext="MS-Files\nplain export fallback",
            modified="2026-12-21T10:00:00Z",
            attachments=[{"name": "scan.png", "id": "att-1"}],
            account_id="acct-icloud",
            folder_id="folder-files",
        ),
        make_note(
            "iCloud",
            "Files",
            "Locked Attached",
            note_id="note-locked-attached",
            password_protected=True,
            modified="2026-12-21T10:00:00Z",
            attachments=[{"name": "secret.png", "id": "att-2"}],
            account_id="acct-icloud",
            folder_id="folder-files",
        ),
        make_note(
            "iCloud",
            "Recently Deleted",
            "Deleted Attached",
            note_id="note-deleted-attached",
            body_html=table_html("99999999"),
            plaintext="Deleted Attached\n99999999",
            modified="2026-12-21T10:00:00Z",
            attachments=[{"name": "scan.png", "id": "att-3"}],
            account_id="acct-icloud",
            folder_id="folder-deleted",
        ),
    ]
    write_state(
        state_path, make_state(accounts=accounts, folders=folders, notes=notes)
    )
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        first = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert first["status"] == "ok"
        assert first["errors"] == []
        state = read_state(state_path)
        text_calls = [
            call for call in state["calls"] if call["tool"] == "get_notes_text"
        ]
        assert len(text_calls) == 1
        assert text_calls[0]["arguments"]["note_ids"] == ["note-files"]

        detail = get_mirrored_note("note-files", db_path=db_path)
        assert detail is not None
        assert "(Aegon) 40095877 | Checked |" in detail["content"]
        assert "base64" not in detail["content"]
        results, warning = retrieve_notes(
            "40095877",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=False,
            client=client,
        )
        assert warning is None
        assert results and results[0]["note_id"] == "note-files"

        second = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert second["stats"]["indexed_notes"] == 0
        assert second["stats"]["unchanged_notes"] == 2
        state = read_state(state_path)
        text_calls = [
            call for call in state["calls"] if call["tool"] == "get_notes_text"
        ]
        assert len(text_calls) == 1

        for note in state["notes"]:
            if note["id"] == "note-files":
                note["body_html"] = table_html("40095878")
                note["modified"] = "2026-12-22T10:00:00Z"
        write_state(state_path, state)

        third = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert third["stats"]["indexed_notes"] == 1
        state = read_state(state_path)
        text_calls = [
            call for call in state["calls"] if call["tool"] == "get_notes_text"
        ]
        assert len(text_calls) == 2
        assert text_calls[-1]["arguments"]["note_ids"] == ["note-files"]
        detail = get_mirrored_note("note-files", db_path=db_path)
        assert detail is not None
        assert "(Aegon) 40095878 | Checked |" in detail["content"]
        assert "40095877" not in detail["content"]
        updated_results, _warning = retrieve_notes(
            "40095878",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=False,
            client=client,
        )
        assert updated_results and updated_results[0]["note_id"] == "note-files"
    finally:
        client.close()


def test_attachment_text_fetch_failure_keeps_plaintext_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    state_path = tmp_path / "state.json"
    accounts = [{"name": "iCloud", "id": "acct-icloud"}]
    folders = [
        make_folder(
            "iCloud",
            "Files",
            folder_id="folder-files",
            account_id="acct-icloud",
        )
    ]
    notes = [
        make_note(
            "iCloud",
            "Files",
            "MS-Files",
            note_id="note-files",
            body_html=(
                "<h1>MS-Files</h1><table><tr><td><div>(Aegon)</div>"
                "<div>40095877</div></td></tr></table>"
            ),
            plaintext="MS-Files\nfallback only 40095877",
            modified="2026-12-21T10:00:00Z",
            attachments=[{"name": "scan.png", "id": "att-1"}],
            account_id="acct-icloud",
            folder_id="folder-files",
        )
    ]
    state = make_state(accounts=accounts, folders=folders, notes=notes)
    state["error_tool"] = "get_notes_text"
    state["error_message"] = "simulated attachment read failure"
    write_state(state_path, state)
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        first = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert first["status"] == "ok"
        assert any(
            "simulated attachment read failure" in str(err.get("error", ""))
            for err in first["errors"]
        )
        detail = get_mirrored_note("note-files", db_path=db_path)
        assert detail is not None
        assert "fallback only 40095877" in detail["content"]
        assert "(Aegon)" not in detail["content"]

        state = read_state(state_path)
        state["error_tool"] = None
        state["error_message"] = ""
        write_state(state_path, state)
        second = sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        assert second["status"] == "ok"
        assert second["errors"] == []
        detail = get_mirrored_note("note-files", db_path=db_path)
        assert detail is not None
        assert "(Aegon) 40095877 |" in detail["content"]
        assert "fallback only" not in detail["content"]
    finally:
        client.close()


def test_retrieve_notes_starts_single_background_refresh_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    mark_notes_stale(db_path)
    monkeypatch.setattr(
        notes_service,
        "hybrid_retrieve_notes",
        lambda *_args, **_kwargs: [],
    )
    started = threading.Event()
    release = threading.Event()
    calls: list[dict] = []

    def slow_sync(**kwargs):
        calls.append(kwargs)
        started.set()
        release.wait(5)
        return {"status": "ok"}

    monkeypatch.setattr(notes_service, "sync_notes", slow_sync)
    try:
        t0 = time.monotonic()
        results, warning = retrieve_notes(
            "anything",
            db_path=db_path,
            qdrant_path=qdrant_path,
            refresh_if_stale=True,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert results == []
        assert warning and "background" in warning.lower()
        assert started.wait(2)

        _results, warning_again = retrieve_notes(
            "anything",
            db_path=db_path,
            qdrant_path=qdrant_path,
            refresh_if_stale=True,
        )
        assert warning_again and "background" in warning_again.lower()
        assert len(calls) == 1
        assert notes_refresh_in_progress() is True
    finally:
        release.set()
    assert wait_for_notes_refresh(timeout=5)
    assert notes_refresh_in_progress() is False
    assert len(calls) == 1


def test_request_notes_refresh_skips_when_sync_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    mark_notes_stale(db_path)
    monkeypatch.setattr(
        notes_service,
        "hybrid_retrieve_notes",
        lambda *_args, **_kwargs: [],
    )

    def fail_sync(**_kwargs):
        raise AssertionError("background sync must not start while lock is held")

    monkeypatch.setattr(notes_service, "sync_notes", fail_sync)
    assert notes_service._SYNC_LOCK.acquire(blocking=False)
    try:
        result = request_notes_refresh(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
        )
        assert result == {"status": "refreshing"}
        assert notes_refresh_in_progress() is False
        results, warning = retrieve_notes(
            "anything",
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            refresh_if_stale=True,
        )
        assert results == []
        assert warning and "background" in warning.lower()
        assert notes_refresh_in_progress() is False
    finally:
        notes_service._SYNC_LOCK.release()


def test_resolve_note_folder_matches_mirror_and_rejects_bad_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    state_path = tmp_path / "state.json"
    accounts = [
        {"name": "iCloud", "id": "acct-icloud"},
        {"name": "Google", "id": "acct-google"},
    ]
    folders = [
        make_folder("iCloud", "Notes", folder_id="folder-notes", account_id="acct-icloud"),
        make_folder(
            "iCloud",
            "Home Projects",
            folder_id="folder-home",
            account_id="acct-icloud",
        ),
        make_folder(
            "iCloud",
            "Archive",
            folder_id="folder-archive",
            account_id="acct-icloud",
        ),
        make_folder(
            "iCloud",
            "Home Projects",
            folder_id="folder-archive-home",
            account_id="acct-icloud",
            parent_id="folder-archive",
        ),
        make_folder(
            "Google",
            "Home Projects",
            folder_id="folder-google-home",
            account_id="acct-google",
        ),
        make_folder(
            "iCloud",
            "Recently Deleted",
            folder_id="folder-deleted",
            account_id="acct-icloud",
        ),
        make_folder(
            "iCloud",
            "Old Drafts",
            folder_id="folder-deleted-child",
            account_id="acct-icloud",
            parent_id="folder-deleted",
        ),
    ]
    notes = [
        make_note(
            "iCloud",
            "Notes",
            "Garden Plans",
            note_id="note-garden",
            account_id="acct-icloud",
            folder_id="folder-notes",
        )
    ]
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))
    db_path = tmp_path / "app.db"
    qdrant_path = tmp_path / "qdrant"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        sync_notes(
            db_path=db_path,
            qdrant_path=qdrant_path,
            embed_fn=_fake_embed,
            client=client,
        )
        resolved = resolve_note_folder(
            folder="Home Projects", account="iCloud", db_path=db_path
        )
        assert resolved == {
            "account": "iCloud",
            "account_id": "acct-icloud",
            "folder": "Home Projects",
            "folder_id": "folder-home",
            "folder_path": "/Home Projects",
        }
        assert resolve_note_folder(
            folder="/Home Projects", account="iCloud", db_path=db_path
        )["folder_id"] == "folder-home"
        assert resolve_note_folder(
            folder="home projects", account="acct-icloud", db_path=db_path
        )["folder_id"] == "folder-home"
        assert resolve_note_folder(
            folder_id="folder-home", db_path=db_path
        )["folder_id"] == "folder-home"
        assert resolve_note_folder(
            folder="/Archive/Home Projects", account="iCloud", db_path=db_path
        )["folder_id"] == "folder-archive-home"
        assert resolve_note_folder(
            folder="Home Projects", account="Google", db_path=db_path
        )["folder_id"] == "folder-google-home"

        with pytest.raises(ValueError, match="ambiguous"):
            resolve_note_folder(folder="Home Projects", db_path=db_path)
        with pytest.raises(ValueError, match="not writable"):
            resolve_note_folder(
                folder="Recently Deleted", account="iCloud", db_path=db_path
            )
        with pytest.raises(ValueError, match="not writable"):
            resolve_note_folder(
                folder="/Recently Deleted/Old Drafts",
                account="iCloud",
                db_path=db_path,
            )
        with pytest.raises(ValueError, match="not found"):
            resolve_note_folder(
                folder="Missing Folder", account="iCloud", db_path=db_path
            )
        with pytest.raises(ValueError, match="required"):
            resolve_note_folder(db_path=db_path)
    finally:
        client.close()
