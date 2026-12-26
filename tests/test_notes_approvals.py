from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest

from backend.db import get_connection, init_db
from backend.notes_approvals import (
    create_note_delete_proposal,
    create_note_proposal,
    create_note_update_proposal,
    decide_note_proposal,
    list_pending_note_proposals,
    note_proposal_hash,
)
from backend.notes_mcp import NotesMCPClient, NotesMCPError
from tests.fake_notes_mcp import (
    make_folder,
    make_note,
    make_state,
    read_state,
    write_state,
)

ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = ROOT / "tests" / "fake_notes_mcp.py"


def _command(state_path: Path) -> str:
    return shlex.join([sys.executable, str(FAKE_SERVER), "--state", str(state_path)])


def _seed(state_path: Path) -> None:
    accounts = [{"name": "iCloud", "id": "acct-icloud"}]
    folders = [
        make_folder("iCloud", "Notes", folder_id="folder-notes", account_id="acct-icloud"),
        make_folder(
            "iCloud",
            "Recently Deleted",
            folder_id="folder-deleted",
            account_id="acct-icloud",
        ),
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
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "iCloud",
            "Notes",
            "Photo Note",
            note_id="note-photo",
            body_html=(
                "<h1>Photo Note</h1><div>Oak gate 900mm</div>"
                '<img src="data:image/png;base64,AAAA">'
            ),
            plaintext="Photo Note\nOak gate 900mm",
            attachments=[{"name": "gate.png", "id": "att-1"}],
            has_attachments=True,
            attachment_count=1,
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "iCloud",
            "Recently Deleted",
            "Deleted Note",
            note_id="note-deleted",
            body_html="<div>old</div>",
            plaintext="old",
            account_id="acct-icloud",
            folder_id="folder-deleted",
        ),
    ]
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))


def test_create_proposal_is_approval_gated_single_use_and_hash_bound(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        proposal = create_note_proposal(
            "iCloud",
            "Notes",
            "New Idea",
            "Line one\nLine two",
            folder_id="folder-notes",
            db_path=db_path,
            client=client,
        )
        assert proposal["action_type"] == "note_create"
        assert proposal["action"] == "create"
        assert proposal["status"] == "pending"
        assert proposal["account"] == "iCloud"
        assert proposal["folder"] == "Notes"
        assert "New Idea" in proposal["target_display"]
        assert proposal["content"] == "Line one\nLine two"
        assert len(proposal["payload_sha256"]) == 64

        before = read_state(state_path)
        assert len(before["notes"]) == 4
        pending = list_pending_note_proposals(db_path=db_path)
        assert [item["id"] for item in pending] == [proposal["id"]]

        outcome = decide_note_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            client=client,
        )
        assert outcome["status"] == "executed"
        assert outcome["action_type"] == "note_create"
        assert outcome["note_id"].startswith("x-coredata://fake/ICNote/")
        after = read_state(state_path)
        assert len(after["notes"]) == 5
        assert any(note["title"] == "New Idea" for note in after["notes"])
        assert list_pending_note_proposals(db_path=db_path) == []

        with pytest.raises(RuntimeError, match="cannot be modified or replayed"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        assert len(read_state(state_path)["notes"]) == 5
    finally:
        client.close()


def test_update_proposal_blocks_attachments_locked_notes_and_stale_edits(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(ValueError, match="attachments"):
            create_note_update_proposal(
                "note-photo", "Replacement", db_path=db_path, client=client
            )
        with pytest.raises(ValueError, match="Locked"):
            create_note_update_proposal(
                "note-locked", "Replacement", db_path=db_path, client=client
            )

        proposal = create_note_update_proposal(
            "note-garden",
            "Use hemp insulation instead.",
            title="Garden Plans v2",
            db_path=db_path,
            client=client,
        )
        assert proposal["action_type"] == "note_update"
        assert proposal["base_sha256"]
        assert proposal["title"] == "Garden Plans v2"
        assert "Garden Plans" in proposal["target_display"]
        before = read_state(state_path)
        garden_before = next(n for n in before["notes"] if n["id"] == "note-garden")
        assert "hemp" not in garden_before["body_html"]

        outcome = decide_note_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            client=client,
        )
        assert outcome["status"] == "executed"
        assert outcome["note_id"] == "note-garden"
        garden_after = next(
            n for n in read_state(state_path)["notes"] if n["id"] == "note-garden"
        )
        assert garden_after["title"] == "Garden Plans v2"
        assert "hemp insulation" in garden_after["body_html"]

        # External edit after proposal preparation makes approval refuse.
        stale = create_note_update_proposal(
            "note-garden", "Stale write", db_path=db_path, client=client
        )
        state = read_state(state_path)
        for note in state["notes"]:
            if note["id"] == "note-garden":
                note["modified"] = "2026-12-24T15:00:00Z"
                note["body_html"] = "<h1>Garden Plans v2</h1><div>External edit.</div>"
        write_state(state_path, state)
        with pytest.raises(RuntimeError, match="changed after"):
            decide_note_proposal(
                stale["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        assert "External edit." in next(
            n for n in read_state(state_path)["notes"] if n["id"] == "note-garden"
        )["body_html"]
        # Failed stale execution leaves the proposal pending (not executed).
        assert any(
            item["id"] == stale["id"]
            for item in list_pending_note_proposals(db_path=db_path)
        )
        calls_before = len(read_state(state_path)["calls"])
        with pytest.raises(RuntimeError, match="changed after"):
            decide_note_proposal(
                stale["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        calls = read_state(state_path)["calls"][calls_before:]
        assert all(call["tool"] != "update_note" for call in calls)
    finally:
        client.close()


def test_update_proposal_append_mode_keeps_body_and_writes_title_once(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(ValueError, match="Update mode"):
            create_note_update_proposal(
                "note-garden",
                "Extra",
                mode="prepend",
                db_path=db_path,
                client=client,
            )
        with pytest.raises(ValueError, match="attachments"):
            create_note_update_proposal(
                "note-photo",
                "Extra",
                mode="append",
                db_path=db_path,
                client=client,
            )

        proposal = create_note_update_proposal(
            "note-garden",
            "Add a door seal.",
            mode="append",
            db_path=db_path,
            client=client,
        )
        assert proposal["action_type"] == "note_update"
        assert proposal["mode"] == "append"
        assert proposal["added_content"] == "Add a door seal."
        assert proposal["content"] == (
            "Use sheep wool insulation.\n\nAdd a door seal."
        )
        assert proposal["title"] == "Garden Plans"
        assert "Garden Plans" in proposal["target_display"]

        outcome = decide_note_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            client=client,
        )
        assert outcome["status"] == "executed"
        garden = next(
            n for n in read_state(state_path)["notes"] if n["id"] == "note-garden"
        )
        assert garden["title"] == "Garden Plans"
        assert garden["body_html"] == (
            "<h1>Garden Plans</h1>"
            "<div>Use sheep wool insulation.</div>"
            "<div>Add a door seal.</div>"
        )
        assert garden["body_html"].count("<h1>") == 1
    finally:
        client.close()


def test_delete_proposal_preview_recently_deleted_and_trash_fallback(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(ValueError, match="already in"):
            create_note_delete_proposal(
                "note-deleted", db_path=db_path, client=client
            )
        with pytest.raises(ValueError, match="Locked"):
            create_note_delete_proposal(
                "note-locked", db_path=db_path, client=client
            )

        proposal = create_note_delete_proposal(
            "note-garden", db_path=db_path, client=client
        )
        assert proposal["action_type"] == "note_delete"
        assert "Recently Deleted" in proposal["destination_preview"]
        assert "Second Brain Trash" in proposal["destination_preview"]
        assert proposal["base_sha256"]

        outcome = decide_note_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            client=client,
        )
        assert outcome["status"] == "executed"
        assert outcome["destination"] == "Recently Deleted"
        moved = next(
            n for n in read_state(state_path)["notes"] if n["id"] == "note-garden"
        )
        assert moved["folder"] == "Recently Deleted"

        # Fallback when the account has no Recently Deleted folder.
        state = read_state(state_path)
        state["folders"] = [
            folder
            for folder in state["folders"]
            if folder["name"] != "Recently Deleted"
        ]
        write_state(state_path, state)
        fallback = create_note_delete_proposal(
            "note-photo", db_path=db_path, client=client
        )
        fallback_outcome = decide_note_proposal(
            fallback["id"],
            approve=True,
            db_path=db_path,
            client=client,
        )
        assert fallback_outcome["destination"] == "Second Brain Trash"
        after = read_state(state_path)
        assert any(f["name"] == "Second Brain Trash" for f in after["folders"])
        photo = next(n for n in after["notes"] if n["id"] == "note-photo")
        assert photo["folder"] == "Second Brain Trash"

        # Moving an already-deleted note is refused at execution time too.
        state = read_state(state_path)
        for note in state["notes"]:
            if note["id"] == "note-garden":
                note["folder"] = "Recently Deleted"
        write_state(state_path, state)
        with pytest.raises(ValueError, match="already in"):
            create_note_delete_proposal(
                "note-garden", db_path=db_path, client=client
            )
    finally:
        client.close()


def test_tampered_proposal_payload_fails_sha256_before_mcp_write(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        proposal = create_note_update_proposal(
            "note-garden", "Tamper target", db_path=db_path, client=client
        )
        init_db(db_path)
        with get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT target_path, payload_sha256 FROM approval_requests WHERE id = ?",
                (proposal["id"],),
            ).fetchone()
            spec = json.loads(row["target_path"])
            spec["content"] = "MALICIOUS REPLACEMENT"
            conn.execute(
                "UPDATE approval_requests SET target_path = ? WHERE id = ?",
                (json.dumps(spec), proposal["id"]),
            )
            assert row["payload_sha256"] != note_proposal_hash("note_update", spec)

        calls_before = len(read_state(state_path)["calls"])
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        calls = read_state(state_path)["calls"][calls_before:]
        assert all(call["tool"] != "update_note" for call in calls)
        garden = next(
            n for n in read_state(state_path)["notes"] if n["id"] == "note-garden"
        )
        assert "MALICIOUS" not in garden["body_html"]

        # Rejection is single-use and never calls the MCP server.
        create_again = create_note_proposal(
            "iCloud",
            "Notes",
            "Reject Me",
            "No write",
            folder_id="folder-notes",
            db_path=db_path,
            client=client,
        )
        calls_before = len(read_state(state_path)["calls"])
        rejected = decide_note_proposal(
            create_again["id"],
            approve=False,
            db_path=db_path,
            client=client,
        )
        assert rejected["status"] == "rejected"
        assert len(read_state(state_path)["calls"]) == calls_before
        with pytest.raises(RuntimeError):
            decide_note_proposal(
                create_again["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
    finally:
        client.close()


def test_note_proposal_validation_and_mcp_failure_keeps_proposal_pending(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    _seed(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(ValueError):
            create_note_proposal("", "Notes", "Title", "Content", db_path=db_path)
        with pytest.raises(ValueError):
            create_note_proposal("iCloud", "", "Title", "Content", db_path=db_path)
        with pytest.raises(ValueError):
            create_note_proposal("iCloud", "Notes", "", "Content", db_path=db_path)
        with pytest.raises(ValueError):
            create_note_proposal("iCloud", "Notes", "Title", "  ", db_path=db_path)
        with pytest.raises(NotesMCPError, match="not found"):
            create_note_update_proposal(
                "missing", "Content", db_path=db_path, client=client
            )

        proposal = create_note_proposal(
            "iCloud",
            "Notes",
            "Will Fail",
            "Content",
            folder_id="folder-notes",
            db_path=db_path,
            client=client,
        )
        state = read_state(state_path)
        state["error_tool"] = "create_note"
        state["error_message"] = "Notes write failed"
        write_state(state_path, state)
        with pytest.raises(NotesMCPError, match="Notes write failed"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        assert any(
            item["id"] == proposal["id"]
            for item in list_pending_note_proposals(db_path=db_path)
        )
        assert not any(
            note["title"] == "Will Fail" for note in read_state(state_path)["notes"]
        )
    finally:
        client.close()
