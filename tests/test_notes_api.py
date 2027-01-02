from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import main, notes_service
from backend.auth import create_session_token, revoke_session_token
from backend.main import app
from backend.notes_mcp import reset_notes_client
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


def _command(state_path: Path) -> str:
    return shlex.join([sys.executable, str(FAKE_SERVER), "--state", str(state_path)])


def _seed_state(state_path: Path) -> None:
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
            modified="2026-12-22T10:00:00Z",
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
            modified="2026-12-23T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
    ]
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_path: Path):
    db_path = tmp_path / "app.db"
    monkeypatch.setenv("SB_DB_PATH", str(db_path))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    monkeypatch.setenv("SB_NOTES_MCP_COMMAND", _command(state_path))
    monkeypatch.setenv("SB_NOTES_MCP_TIMEOUT_SECONDS", "10")
    reset_notes_client()

    real_sync = notes_service.sync_notes
    real_retrieve = notes_service.retrieve_notes

    def sync_with_fake_embed(**kwargs):
        kwargs.setdefault("embed_fn", _fake_embed)
        return real_sync(**kwargs)

    def retrieve_with_fake_embed(query, **kwargs):
        kwargs.setdefault("embed_fn", _fake_embed)
        return real_retrieve(query, **kwargs)

    monkeypatch.setattr(main, "sync_notes", sync_with_fake_embed)
    monkeypatch.setattr(main, "retrieve_notes", retrieve_with_fake_embed)
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    return db_path


@pytest.fixture()
def auth_headers():
    token = create_session_token("test-user")
    try:
        yield {"Authorization": f"Bearer {token}"}
    finally:
        revoke_session_token(token)


def test_notes_routes_require_auth_and_refresh_status_recent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    _setup_env(tmp_path, monkeypatch, state_path)
    client = TestClient(app)
    try:
        assert client.get("/api/notes/status").status_code == 401
        assert client.post("/api/notes/refresh").status_code == 401
        assert client.get("/api/notes/recent").status_code == 401
        assert (
            client.get("/api/notes/detail", params={"note_id": "note-garden"}).status_code
            == 401
        )
        assert client.post("/api/notes/create-proposal", json={}).status_code == 401

        before = client.get("/api/notes/status", headers=auth_headers)
        assert before.status_code == 200
        assert before.json()["enabled"] is True
        assert before.json()["available"] is False
        assert before.json()["counts"]["indexed_notes"] == 0

        refreshed = client.post("/api/notes/refresh", headers=auth_headers)
        assert refreshed.status_code == 200
        body = refreshed.json()
        assert body["status"] == "ok"
        assert body["counts"]["total_notes"] == 3
        assert body["counts"]["indexed_notes"] == 2
        assert body["counts"]["locked_notes"] == 1
        assert body["counts"]["attachment_notes"] == 1
        assert body["warning"] is None

        status = client.get("/api/notes/status", headers=auth_headers).json()
        assert status["available"] is True
        assert status["last_sync_at"]
        assert status["accounts"][0]["name"] == "iCloud"
        assert status["counts"]["folders"] == 2

        folders = client.get("/api/notes/folders", headers=auth_headers).json()
        assert folders["accounts"][0]["name"] == "iCloud"
        assert {f["name"] for f in folders["folders"]} == {"Notes", "Recently Deleted"}
        assert folders["recently_deleted"][0]["folder"] == "Recently Deleted"

        recent = client.get("/api/notes/recent?limit=2", headers=auth_headers).json()
        titles = [note["title"] for note in recent["notes"]]
        assert titles == ["Photo Note", "Garden Plans"]
        assert recent["notes"][0]["has_attachments"] is True
        assert "sheep wool" in recent["notes"][1]["excerpt"]

        detail = client.get(
            "/api/notes/detail",
            params={"note_id": "note-garden"},
            headers=auth_headers,
        )
        assert detail.status_code == 200
        detail_note = detail.json()["note"]
        assert detail_note["title"] == "Garden Plans"
        assert detail_note["body"] == "Use sheep wool insulation."
        assert detail_note["content"].startswith("# Garden Plans")
        assert detail_note["has_attachments"] is False
        for hidden_id in ("note-locked", "note-deleted", "missing-note"):
            hidden = client.get(
                "/api/notes/detail",
                params={"note_id": hidden_id},
                headers=auth_headers,
            )
            assert hidden.status_code == 404
    finally:
        client.close()
        reset_notes_client()


def test_notes_refresh_failure_returns_502_and_records_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    state = read_state(state_path)
    state["error_tool"] = "export_notes"
    state["error_message"] = "Not authorized to send Apple events to Notes."
    write_state(state_path, state)
    _setup_env(tmp_path, monkeypatch, state_path)
    client = TestClient(app)
    try:
        response = client.post("/api/notes/refresh", headers=auth_headers)
        assert response.status_code == 502
        assert "Not authorized" in response.json()["detail"]
        status = client.get("/api/notes/status", headers=auth_headers).json()
        assert status["available"] is False
        assert "Not authorized" in status["last_error"]
    finally:
        client.close()
        reset_notes_client()


def test_notes_refresh_disabled_returns_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_NOTES_ENABLED", "0")
    client = TestClient(app)
    try:
        response = client.post("/api/notes/refresh", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "disabled"
    finally:
        client.close()


def test_disabled_notes_skips_retrieval_and_blocks_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    _setup_env(tmp_path, monkeypatch, state_path)
    calls: list[dict] = []

    def fake_query_ollama(message, **kwargs):
        calls.append({"message": message, **kwargs})
        return {
            "reply": "Answer without reading Apple Notes.",
            "input_tokens": 2,
            "output_tokens": 2,
            "total_tokens": 4,
        }

    monkeypatch.setattr(main, "query_ollama", fake_query_ollama)
    client = TestClient(app)
    try:
        refreshed = client.post("/api/notes/refresh", headers=auth_headers)
        assert refreshed.status_code == 200

        monkeypatch.setenv("SB_NOTES_ENABLED", "0")
        response = client.post(
            "/chat",
            json={
                "message": "What insulation for the garden?",
                "scope": "notes",
            },
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["reply"] == "Answer without reading Apple Notes."
        assert body["note_sources"] == []
        assert body["used_notes"] is False
        assert "disabled" in body["notes_warning"].lower()
        assert calls[-1]["notes_retrieved"] == []

        create = client.post(
            "/api/notes/create-proposal",
            json={
                "account": "iCloud",
                "folder": "Notes",
                "title": "Blocked",
                "content": "No write when disabled",
            },
            headers=auth_headers,
        )
        assert create.status_code == 400
        assert "disabled" in create.json()["detail"].lower()

        update = client.post(
            "/api/notes/note-garden/update-proposal",
            json={"content": "Blocked"},
            headers=auth_headers,
        )
        assert update.status_code == 400

        delete = client.post(
            "/api/notes/note-garden/delete-proposal",
            json={},
            headers=auth_headers,
        )
        assert delete.status_code == 400

        pending = client.post(
            "/api/notes/create-proposal",
            json={
                "account": "iCloud",
                "folder": "Notes",
                "title": "Before disabling",
                "content": "Prepared while enabled",
            },
            headers=auth_headers,
        )
        # Still disabled, so no proposal can be prepared now.
        assert pending.status_code == 400
    finally:
        client.close()
        reset_notes_client()


def test_note_proposal_routes_create_update_delete_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    _setup_env(tmp_path, monkeypatch, state_path)
    client = TestClient(app)
    try:
        invalid = client.post(
            "/api/notes/create-proposal",
            json={"account": "iCloud", "folder": "Notes", "title": "T", "content": " "},
            headers=auth_headers,
        )
        assert invalid.status_code == 400

        create = client.post(
            "/api/notes/create-proposal",
            json={
                "account": "iCloud",
                "folder": "Notes",
                "folder_id": "folder-notes",
                "title": "Proposal Note",
                "content": "Line one\nLine two",
            },
            headers=auth_headers,
        )
        assert create.status_code == 200
        created_prop = create.json()["proposal"]
        assert created_prop["action_type"] == "note_create"
        assert "Proposal Note" in created_prop["target_display"]
        pending = client.get("/api/notes/proposals", headers=auth_headers).json()
        assert [p["id"] for p in pending["proposals"]] == [created_prop["id"]]
        assert len(read_state(state_path)["notes"]) == 3

        executed = client.post(
            f"/api/notes/proposals/{created_prop['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert executed.status_code == 200
        assert executed.json()["status"] == "executed"
        new_note_id = executed.json()["note_id"]
        assert len(read_state(state_path)["notes"]) == 4

        replay = client.post(
            f"/api/notes/proposals/{created_prop['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert replay.status_code in (400, 409)
        assert len(read_state(state_path)["notes"]) == 4

        blocked_attachment = client.post(
            "/api/notes/note-photo/update-proposal",
            json={"content": "Replace"},
            headers=auth_headers,
        )
        assert blocked_attachment.status_code == 400
        assert "attachments" in blocked_attachment.json()["detail"]

        blocked_locked = client.post(
            "/api/notes/note-locked/delete-proposal",
            json={},
            headers=auth_headers,
        )
        assert blocked_locked.status_code == 400
        assert "Locked" in blocked_locked.json()["detail"]

        invalid_update_mode = client.post(
            f"/api/notes/{new_note_id}/update-proposal",
            json={"content": "x", "mode": "prepend"},
            headers=auth_headers,
        )
        assert invalid_update_mode.status_code == 400
        assert "Update mode" in invalid_update_mode.json()["detail"]

        update = client.post(
            f"/api/notes/{new_note_id}/update-proposal",
            json={
                "title": "Proposal Note v2",
                "content": "Rewritten body",
                "mode": "replace",
            },
            headers=auth_headers,
        )
        assert update.status_code == 200
        update_prop = update.json()["proposal"]
        assert update_prop["action_type"] == "note_update"
        assert update_prop["mode"] == "replace"
        update_decided = client.post(
            f"/api/notes/proposals/{update_prop['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert update_decided.status_code == 200
        updated_note = next(
            n for n in read_state(state_path)["notes"] if n["id"] == new_note_id
        )
        assert updated_note["title"] == "Proposal Note v2"
        assert "Rewritten body" in updated_note["plaintext"]

        append = client.post(
            f"/api/notes/{new_note_id}/update-proposal",
            json={
                "title": "Proposal Note v2",
                "content": "Appended line",
                "mode": "append",
            },
            headers=auth_headers,
        )
        assert append.status_code == 200
        append_prop = append.json()["proposal"]
        assert append_prop["mode"] == "append"
        assert append_prop["added_content"] == "Appended line"
        assert append_prop["final_content"] == "Rewritten body\n\nAppended line"
        append_decided = client.post(
            f"/api/notes/proposals/{append_prop['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert append_decided.status_code == 200
        appended_note = next(
            n for n in read_state(state_path)["notes"] if n["id"] == new_note_id
        )
        assert appended_note["title"] == "Proposal Note v2"
        assert appended_note["body_html"] == (
            "<h1>Proposal Note v2</h1>"
            "<div>Rewritten body</div>"
            "<div>Appended line</div>"
        )

        delete = client.post(
            f"/api/notes/{new_note_id}/delete-proposal",
            json={},
            headers=auth_headers,
        )
        assert delete.status_code == 200
        delete_prop = delete.json()["proposal"]
        assert delete_prop["action_type"] == "note_delete"
        assert "Recently Deleted" in delete_prop["destination_preview"]
        assert "Second Brain Trash" in delete_prop["destination_preview"]
        delete_decided = client.post(
            f"/api/notes/proposals/{delete_prop['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert delete_decided.status_code == 200
        assert delete_decided.json()["destination"] == "Recently Deleted"
        deleted_note = next(
            n for n in read_state(state_path)["notes"] if n["id"] == new_note_id
        )
        assert deleted_note["folder"] == "Recently Deleted"

        missing_decide = client.post(
            "/api/notes/proposals/not-a-real-id/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert missing_decide.status_code == 404
        missing_update = client.post(
            "/api/notes/missing-note/update-proposal",
            json={"content": "x"},
            headers=auth_headers,
        )
        assert missing_update.status_code == 502
    finally:
        client.close()
        reset_notes_client()


def test_chat_scope_routing_offer_citations_and_history_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    _setup_env(tmp_path, monkeypatch, state_path)
    calls: list[dict] = []

    def fake_query_ollama(message, **kwargs):
        calls.append({"message": message, **kwargs})
        return {
            "reply": "Mocked reply",
            "input_tokens": 3,
            "output_tokens": 2,
            "total_tokens": 5,
        }

    monkeypatch.setattr(main, "query_ollama", fake_query_ollama)
    client = TestClient(app)
    try:
        refreshed = client.post("/api/notes/refresh", headers=auth_headers)
        assert refreshed.status_code == 200

        # Projects default: no project hits -> offer Notes because mirror indexed > 0.
        first = client.post(
            "/chat",
            json={"message": "What are the gate measurements?"},
            headers=auth_headers,
        )
        assert first.status_code == 200
        first_body = first.json()
        assert first_body["scope_used"] == "projects"
        assert first_body["used_notes"] is False
        assert first_body["offer_notes_search"] is True
        assert "In my notes" in first_body["reply"]
        assert calls[-1]["scope"] == "projects"
        assert calls[-1]["notes_retrieved"] == []
        conv_id = first_body["conversation_id"]

        # Deterministic phrase switches Projects default to Notes and cites notes.
        notes_turn = client.post(
            "/chat",
            json={
                "message": "In my notes, what insulation for the garden?",
                "conversation_id": conv_id,
            },
            headers=auth_headers,
        )
        assert notes_turn.status_code == 200
        notes_body = notes_turn.json()
        assert notes_body["scope_used"] == "notes"
        assert notes_body["used_notes"] is True
        assert notes_body["note_sources"]
        source = notes_body["note_sources"][0]
        assert source["account"] == "iCloud"
        assert source["folder"] == "Notes"
        assert source["title"] == "Garden Plans"
        assert calls[-1]["scope"] == "notes"
        assert calls[-1]["notes_retrieved"]
        assert calls[-1]["notes_retrieved"][0]["title"] == "Garden Plans"

        # Explicit Notes selector wins over regular wording.
        selected = client.post(
            "/chat",
            json={
                "message": "What insulation for the garden?",
                "conversation_id": conv_id,
                "scope": "notes",
            },
            headers=auth_headers,
        )
        assert selected.status_code == 200
        assert selected.json()["scope_used"] == "notes"
        assert selected.json()["used_notes"] is True
        # Notes-only prior assistant turns are withheld from a later Projects turn.
        project_turn = client.post(
            "/chat",
            json={
                "message": "Summarise the project files",
                "conversation_id": conv_id,
                "scope": "both",
            },
            headers=auth_headers,
        )
        assert project_turn.status_code == 200
        assert project_turn.json()["scope_used"] == "both"
        # Explicit Both selector searches both sources.
        both_turn = client.post(
            "/chat",
            json={
                "message": "Compare project and note details",
                "conversation_id": conv_id,
                "scope": "both",
            },
            headers=auth_headers,
        )
        assert both_turn.status_code == 200
        assert both_turn.json()["scope_used"] == "both"

        # Start a fresh conversation where first turn is Notes, then Projects.
        fresh_notes = client.post(
            "/chat",
            json={"message": "Check my notes about insulation", "scope": "notes"},
            headers=auth_headers,
        )
        fresh_conv = fresh_notes.json()["conversation_id"]
        after_notes = client.post(
            "/chat",
            json={
                "message": "What do the project files say?",
                "conversation_id": fresh_conv,
                "scope": "projects",
            },
            headers=auth_headers,
        )
        assert after_notes.status_code == 200
        history = calls[-1]["history"]
        assistant_contents = [
            item["content"] for item in history if item["role"] == "assistant"
        ]
        assert assistant_contents == []
        assert [item["role"] for item in history] == ["user"]

        invalid_scope = client.post(
            "/chat",
            json={"message": "hello", "scope": "everything"},
            headers=auth_headers,
        )
        assert invalid_scope.status_code == 400
    finally:
        client.close()
        reset_notes_client()


def test_chat_notes_warning_on_retrieval_failure_is_non_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    monkeypatch.setenv("SB_NOTES_MCP_COMMAND", "/definitely/missing/notes-mcp")
    reset_notes_client()
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        main,
        "query_ollama",
        lambda *_args, **_kwargs: {
            "reply": "Answer without notes.",
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
        },
    )
    client = TestClient(app)
    try:
        response = client.post(
            "/chat",
            json={"message": "Check my notes about garden", "scope": "notes"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["reply"] == "Answer without notes."
        assert body["notes_warning"]
        assert body["note_sources"] == []
        assert body["used_notes"] is True
    finally:
        client.close()
        reset_notes_client()


def test_chat_note_proposal_resolves_folder_requires_approval_and_syncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    state = read_state(state_path)
    state["folders"].append(
        make_folder(
            "iCloud",
            "Home Projects",
            folder_id="folder-home",
            account_id="acct-icloud",
        )
    )
    write_state(state_path, state)
    _setup_env(tmp_path, monkeypatch, state_path)
    calls: list[dict] = []

    def fake_query_ollama(message, **kwargs):
        calls.append({"message": message, **kwargs})
        return {
            "reply": (
                "Prepared an Apple Note proposal for review.\n"
                '<<<NOTE_PROPOSAL {"folder": "/Home Projects", "account": "iCloud", '
                '"title": "Under Stairs Shoe Rack", '
                '"content": "Plan the under stairs shoe rack."} NOTE_PROPOSAL>>>'
            ),
            "input_tokens": 3,
            "output_tokens": 2,
            "total_tokens": 5,
        }

    monkeypatch.setattr(main, "query_ollama", fake_query_ollama)
    client = TestClient(app)
    try:
        refreshed = client.post("/api/notes/refresh", headers=auth_headers)
        assert refreshed.status_code == 200

        response = client.post(
            "/chat",
            json={
                "message": (
                    "Add projects/2027/under-stairs-shoe-rack/ to Mac Notes "
                    "under Home Projects"
                )
            },
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["scope_used"] == "both"
        assert body["pending_proposal"] is None
        assert "NOTE_PROPOSAL" not in body["reply"]
        assert calls[-1]["notes_enabled"] is True
        prompt_folders = calls[-1]["note_folders"]
        assert {"account": "iCloud", "path": "/Home Projects"} in prompt_folders
        assert all(folder["path"] != "/Recently Deleted" for folder in prompt_folders)

        proposal = body["pending_note_proposal"]
        assert proposal is not None
        assert proposal["action_type"] == "note_create"
        assert proposal["status"] == "pending"
        assert proposal["account"] == "iCloud"
        assert proposal["folder"] == "Home Projects"
        assert proposal["folder_id"] == "folder-home"
        assert proposal["folder_path"] == "/Home Projects"
        assert proposal["title"] == "Under Stairs Shoe Rack"
        assert proposal["content"] == "Plan the under stairs shoe rack."
        assert "Apple Notes / iCloud · /Home Projects / Under Stairs Shoe Rack" == (
            proposal["target_display"]
        )

        pending = client.get("/api/notes/proposals", headers=auth_headers).json()
        assert [item["id"] for item in pending["proposals"]] == [proposal["id"]]
        assert len(read_state(state_path)["notes"]) == 3

        approved = client.post(
            f"/api/notes/proposals/{proposal['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert approved.status_code == 200
        outcome = approved.json()
        assert outcome["status"] == "executed"
        assert outcome["action_type"] == "note_create"
        after = read_state(state_path)
        assert len(after["notes"]) == 4
        created = next(
            note for note in after["notes"] if note["id"] == outcome["note_id"]
        )
        assert created["title"] == "Under Stairs Shoe Rack"
        assert created["folder"] == "Home Projects"
        assert created["folder_id"] == "folder-home"

        # Refresh the mirror and verify the approved note appears in Home Projects.
        assert client.post("/api/notes/refresh", headers=auth_headers).status_code == 200
        folder_notes = client.get(
            "/api/notes/folder-notes",
            params={
                "account_id": "acct-icloud",
                "account": "iCloud",
                "folder_id": "folder-home",
            },
            headers=auth_headers,
        )
        assert folder_notes.status_code == 200
        titles = [note["title"] for note in folder_notes.json()["notes"]]
        assert titles == ["Under Stairs Shoe Rack"]

        # Unknown folders and unparseable blocks are blocked without queueing.
        def fake_missing_folder(message, **kwargs):
            return {
                "reply": (
                    '<<<NOTE_PROPOSAL {"folder": "Missing Folder", "title": "T", '
                    '"content": "Body"} NOTE_PROPOSAL>>>'
                ),
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            }

        monkeypatch.setattr(main, "query_ollama", fake_missing_folder)
        blocked = client.post(
            "/chat",
            json={"message": "Add this to Mac Notes under Missing Folder"},
            headers=auth_headers,
        )
        assert blocked.status_code == 200
        blocked_body = blocked.json()
        assert blocked_body["pending_note_proposal"] is None
        assert "Apple Notes proposal blocked" in blocked_body["reply"]
        assert "not found" in blocked_body["reply"]
        assert client.get("/api/notes/proposals", headers=auth_headers).json() == {
            "proposals": []
        }

        monkeypatch.setattr(
            main,
            "query_ollama",
            lambda *_args, **_kwargs: {
                "reply": "Bad block <<<NOTE_PROPOSAL not-json NOTE_PROPOSAL>>>",
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
            },
        )
        malformed = client.post(
            "/chat",
            json={"message": "Add this to Mac Notes under Home Projects"},
            headers=auth_headers,
        )
        assert malformed.status_code == 200
        malformed_body = malformed.json()
        assert malformed_body["pending_note_proposal"] is None
        assert "could not be parsed" in malformed_body["reply"]
        assert "NOTE_PROPOSAL" not in malformed_body["reply"]
    finally:
        client.close()
        reset_notes_client()


def test_chat_project_note_placeholder_is_replaced_with_project_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    state_path = tmp_path / "state.json"
    _seed_state(state_path)
    state = read_state(state_path)
    state["folders"].append(
        make_folder(
            "iCloud",
            "Home Projects",
            folder_id="folder-home",
            account_id="acct-icloud",
        )
    )
    write_state(state_path, state)
    _setup_env(tmp_path, monkeypatch, state_path)
    project_rel = "2027/under-stairs-shoe-rack"
    monkeypatch.setattr(
        main,
        "hybrid_retrieve",
        lambda *_args, **_kwargs: [
            {
                "project_rel_path": project_rel,
                "file_rel_path": "measurements.md",
                "content": "Width 900mm; height 1800mm.",
                "matched_by": ["keyword"],
                "rrf_score": 0.5,
            },
            {
                "project_rel_path": project_rel,
                "file_rel_path": "next-actions.md",
                "content": "Order brackets and paint the panels.",
                "matched_by": ["keyword"],
                "rrf_score": 0.4,
            },
        ],
    )
    monkeypatch.setattr(
        main,
        "query_ollama",
        lambda *_args, **_kwargs: {
            "reply": (
                "Prepared an Apple Note proposal for review.\n"
                '<<<NOTE_PROPOSAL {"folder": "/Home Projects", "account": "iCloud", '
                '"title": "Under-stairs shoe rack", '
                '"content": "Under-stairs shoe rack '
                '(projects/2027/under-stairs-shoe-rack/) in notes"} NOTE_PROPOSAL>'
            ),
            "input_tokens": 3,
            "output_tokens": 2,
            "total_tokens": 5,
        },
    )
    client = TestClient(app)
    try:
        assert client.post("/api/notes/refresh", headers=auth_headers).status_code == 200
        response = client.post(
            "/chat",
            json={
                "message": (
                    "add projects/2027/under-stairs-shoe-rack/ to my MAC notes "
                    "under Home Projects"
                )
            },
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert "NOTE_PROPOSAL" not in body["reply"]
        proposal = body["pending_note_proposal"]
        assert proposal is not None
        assert "Project: Under-stairs shoe rack" in proposal["content"]
        assert "Path: projects/2027/under-stairs-shoe-rack/" in proposal["content"]
        assert "Width 900mm; height 1800mm." in proposal["content"]
        assert "Order brackets and paint the panels." in proposal["content"]

        approved = client.post(
            f"/api/notes/proposals/{proposal['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert approved.status_code == 200
        outcome = approved.json()
        created = next(
            note
            for note in read_state(state_path)["notes"]
            if note["id"] == outcome["note_id"]
        )
        assert "Width 900mm; height 1800mm." in created["body_html"]
        assert "Order brackets and paint the panels." in created["body_html"]
    finally:
        client.close()
        reset_notes_client()


def test_chat_note_proposal_blocked_when_notes_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_headers
) -> None:
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))
    monkeypatch.setenv("SB_NOTES_ENABLED", "0")
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        main,
        "query_ollama",
        lambda *_args, **_kwargs: {
            "reply": (
                '<<<NOTE_PROPOSAL {"folder": "/Home Projects", "title": "T", '
                '"content": "Body"} NOTE_PROPOSAL>>>'
            ),
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
        },
    )
    client = TestClient(app)
    try:
        response = client.post(
            "/chat",
            json={"message": "Add this to Mac Notes under Home Projects"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["pending_note_proposal"] is None
        assert "disabled" in body["reply"].lower()
        assert client.get("/api/notes/proposals", headers=auth_headers).json() == {
            "proposals": []
        }
    finally:
        client.close()
        reset_notes_client()
