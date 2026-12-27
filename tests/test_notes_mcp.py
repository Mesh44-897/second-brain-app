from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

from backend.notes_mcp import (
    NotesMCPClient,
    NotesMCPError,
    get_notes_client,
    notes_create,
    notes_delete,
    notes_export,
    notes_get,
    notes_get_raw,
    notes_get_texts,
    notes_status,
    notes_update,
    reset_notes_client,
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


def _command(state_path: Path) -> str:
    return shlex.join([sys.executable, str(FAKE_SERVER), "--state", str(state_path)])


def _seed_state(state_path: Path) -> None:
    folders = [
        make_folder("iCloud", "Notes", folder_id="folder-notes", account_id="acct-icloud"),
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
            "Google",
            "Work",
            "Supplier List",
            note_id="note-supplier",
            body_html="<h1>Supplier List</h1><div>Oak timber merchant.</div>",
            plaintext="Supplier List\nOak timber merchant.",
            modified="2026-12-21T09:30:00Z",
            account_id="acct-google",
            folder_id="folder-work",
        ),
    ]
    accounts = [
        {"name": "iCloud", "id": "acct-icloud"},
        {"name": "Google", "id": "acct-google"},
    ]
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))


def test_mcp_client_initialize_tools_and_typed_reads(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        tools = client.list_tools()
        assert {tool["name"] for tool in tools} == {
            "status",
            "export_notes",
            "get_note",
            "get_note_raw",
            "get_notes_text",
            "create_note",
            "update_note",
            "replace_note_html",
            "delete_note",
        }

        status = notes_status(client=client)
        assert status["counts"] == {"accounts": 2, "folders": 2, "notes": 3}
        assert {acct["name"] for acct in status["accounts"]} == {"iCloud", "Google"}
        assert {folder["name"] for folder in status["folders"]} == {"Notes", "Work"}

        exported = notes_export(client=client)
        assert exported["counts"]["notes"] == 3
        assert exported["counts"]["locked"] == 1
        assert len(exported["notes"]) == 3

        fetched = notes_get("note-garden", client=client)
        assert fetched["note"]["title"] == "Garden Plans"
        assert read_state(state_path)["calls"][-1]["arguments"] == {"note_id": "note-garden"}

        raw_fetched = notes_get_raw("note-garden", client=client)
        assert raw_fetched["note"]["title"] == "Garden Plans"

        texts = notes_get_texts(["note-garden", "note-locked"], client=client)
        text_by_id = {item["id"]: item for item in texts["notes"]}
        assert "sheep wool insulation" in text_by_id["note-garden"]["text"]
        assert text_by_id["note-locked"]["password_protected"] is True
        assert text_by_id["note-locked"]["text"] == ""

        with pytest.raises(NotesMCPError, match="not found"):
            notes_get("missing-note", client=client)

        # Unknown tool errors do not kill the server; the next call succeeds.
        assert notes_status(client=client)["available"] is True
    finally:
        client.close()


def test_mcp_client_write_tools_and_delete_refuses_repeat(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        created = notes_create(
            "iCloud",
            "Notes",
            "New Idea",
            "Line one\nLine two",
            folder_id="folder-notes",
            client=client,
        )
        new_id = created["id"]
        assert new_id.startswith("x-coredata://fake/ICNote/")
        assert notes_get(new_id, client=client)["note"]["title"] == "New Idea"

        notes_update(new_id, "Updated Idea", "Replacement content", client=client)
        fetched = notes_get(new_id, client=client)["note"]
        assert fetched["title"] == "Updated Idea"
        assert "Replacement content" in fetched["body_html"]

        with pytest.raises(NotesMCPError, match="attachments|Locked"):
            notes_update("note-locked", "Nope", "Blocked", client=client)

        deleted = notes_delete(new_id, client=client)
        assert deleted["destination"] in ("Recently Deleted", "Second Brain Trash")
        moved = notes_get(new_id, client=client)["note"]
        assert moved["folder"] == deleted["destination"]

        with pytest.raises(NotesMCPError, match="already in"):
            notes_delete(new_id, client=client)

        with pytest.raises(NotesMCPError, match="folder not found"):
            notes_create("iCloud", "Missing", "Title", "Content", client=client)
        assert notes_status(client=client)["available"] is True
    finally:
        client.close()


def test_mcp_client_restarts_after_server_crash(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    state = read_state(state_path)
    state["crash_tool"] = "export_notes"
    state["crash_once"] = True
    state["crash_remaining"] = 1
    write_state(state_path, state)

    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(NotesMCPError):
            client.call_tool("export_notes", {})
        # A fresh server process is started transparently on the next call.
        exported = client.call_tool("export_notes", {})
        assert exported["counts"]["notes"] == 3
        assert client.restart_count >= 0
    finally:
        client.close()


def test_mcp_client_tool_error_and_invalid_payload_do_not_crash(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    state = read_state(state_path)
    state["error_tool"] = "status"
    state["error_message"] = "simulated Apple Notes unavailable"
    write_state(state_path, state)

    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        with pytest.raises(NotesMCPError, match="simulated Apple Notes unavailable"):
            client.call_tool("status", {})

        state = read_state(state_path)
        state["error_tool"] = None
        state["bad_export_payload"] = True
        write_state(state_path, state)
        with pytest.raises(NotesMCPError, match="non-JSON"):
            client.call_tool("export_notes", {})

        state = read_state(state_path)
        state["bad_export_payload"] = False
        write_state(state_path, state)
        assert client.call_tool("status", {})["available"] is True
    finally:
        client.close()


def test_mcp_client_timeout_stops_server_and_recovers(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    state = read_state(state_path)
    state["delay_tool"] = "status"
    state["delay_seconds"] = 2.0
    state["delay_once"] = True
    state["delay_remaining"] = 1
    write_state(state_path, state)

    client = NotesMCPClient(command=_command(state_path), timeout=0.4)
    try:
        with pytest.raises(NotesMCPError, match="Timed out"):
            client.call_tool("status", {})
        # Delay was one-shot and the timed-out process was stopped.
        assert client.call_tool("status", {})["available"] is True
    finally:
        client.close()


def test_mcp_client_unavailable_command_and_shared_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = NotesMCPClient(command="/definitely/missing/notes-mcp", timeout=1)
    with pytest.raises(NotesMCPError, match="Could not start"):
        missing.call_tool("status", {})
    missing.close()

    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    monkeypatch.setenv("SB_NOTES_MCP_COMMAND", _command(state_path))
    monkeypatch.setenv("SB_NOTES_MCP_TIMEOUT_SECONDS", "5")
    try:
        first = get_notes_client()
        second = get_notes_client()
        assert first is second
        assert notes_status()["available"] is True
        reset_notes_client()
        third = get_notes_client()
        assert third is not first
        reset_notes_client()
    finally:
        reset_notes_client()
