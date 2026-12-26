from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import main, notes_service
from backend.auth import create_session_token, revoke_session_token
from backend.db import get_connection
from backend.notes_approvals import (
    create_note_update_proposal,
    decide_note_proposal,
    get_attachment_edit_view,
    list_pending_note_proposals,
)
from backend.notes_attachment_edit import (
    AttachmentEditError,
    attachment_view,
    parse_attachment_body,
    render_attachment_body,
    segment_texts,
)
from backend.notes_index import (
    build_folder_tree,
    get_mirrored_note,
    list_folder_notes,
    normalize_folders,
    sync_notes_keyword_index,
)
from backend.notes_mcp import NotesMCPClient, reset_notes_client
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


def _tree_folders() -> tuple[list[dict], list[dict]]:
    accounts = [{"name": "All iCloud", "id": "acct-icloud"}]
    folders = [
        make_folder("All iCloud", "Notes", folder_id="f-notes", account_id="acct-icloud"),
        make_folder(
            "All iCloud",
            "Hall",
            folder_id="f-hall",
            account_id="acct-icloud",
            parent_id="f-notes",
        ),
        make_folder("All iCloud", "Empty", folder_id="f-empty", account_id="acct-icloud"),
        make_folder(
            "All iCloud",
            "Personal",
            folder_id="f-personal",
            account_id="acct-icloud",
        ),
        make_folder(
            "All iCloud",
            "Jobs",
            folder_id="f-jobs",
            account_id="acct-icloud",
            parent_id="f-personal",
        ),
        make_folder(
            "All iCloud",
            "Company",
            folder_id="f-company",
            account_id="acct-icloud",
            parent_id="f-jobs",
        ),
        make_folder(
            "All iCloud",
            "Login",
            folder_id="f-login",
            account_id="acct-icloud",
            parent_id="f-company",
        ),
        make_folder(
            "All iCloud",
            "X% Archive",
            folder_id="f-xarchive",
            account_id="acct-icloud",
        ),
        make_folder(
            "All iCloud",
            "Projects",
            folder_id="f-projects",
            account_id="acct-icloud",
            parent_id="f-xarchive",
        ),
        make_folder(
            "All iCloud",
            "11th Sept - Planning Meeting",
            folder_id="f-11th",
            account_id="acct-icloud",
            parent_id="f-projects",
        ),
        make_folder(
            "All iCloud",
            "Recently Deleted",
            folder_id="f-deleted",
            account_id="acct-icloud",
        ),
    ]
    return accounts, folders


def test_folder_normalization_builds_nested_paths_empty_and_cycles() -> None:
    accounts, folders = _tree_folders()
    normalized = normalize_folders(folders, accounts)
    by_id = {folder["id"]: folder for folder in normalized}
    assert by_id["f-notes"]["path"] == "/Notes"
    assert by_id["f-hall"]["path"] == "/Notes/Hall"
    assert by_id["f-hall"]["depth"] == 1
    assert by_id["f-login"]["path"] == "/Personal/Jobs/Company/Login"
    assert by_id["f-login"]["depth"] == 3
    assert (
        by_id["f-11th"]["path"]
        == "/X% Archive/Projects/11th Sept - Planning Meeting"
    )
    assert "/" in by_id["f-11th"]["path"] and "%" in by_id["f-11th"]["path"]
    assert by_id["f-empty"]["path"] == "/Empty"
    assert by_id["f-hall"]["parent_id"] == "f-notes"

    tree = build_folder_tree(normalized, accounts)
    assert tree[0]["name"] == "All iCloud"
    assert tree[0]["note_count"] == 0
    root_names = [node["name"] for node in tree[0]["children"]]
    assert root_names == [
        "Notes",
        "Empty",
        "Personal",
        "X% Archive",
        "Recently Deleted",
    ]
    notes_node = tree[0]["children"][0]
    assert notes_node["children"][0]["path"] == "/Notes/Hall"

    # Legacy flat folders still resolve to account-root folders.
    legacy = normalize_folders(
        [
            {
                "account": "All iCloud",
                "account_id": "acct-icloud",
                "name": "Flat",
                "id": "f-flat",
                "folder_id": "f-flat",
                "note_count": 2,
            }
        ],
        accounts,
    )
    assert legacy[0]["path"] == "/Flat"
    assert legacy[0]["parent_id"] == "acct-icloud"

    # A cyclic parent chain must not recurse forever or lose the folder.
    cyclic = normalize_folders(
        [
            make_folder("All iCloud", "A", folder_id="a", parent_id="b"),
            make_folder("All iCloud", "B", folder_id="b", parent_id="a"),
        ],
        accounts,
    )
    assert {item["id"] for item in cyclic} == {"a", "b"}
    assert all(item["path"].startswith("/") for item in cyclic)


def _attachment_fixture_notes() -> list[dict]:
    image_html = (
        "<h1>Gate Note</h1>"
        "<div>Oak gate 900mm</div>"
        '<img src="data:image/png;base64,AAAA">'
        "<div>After image</div>"
    )
    pdf_html = (
        "<h1>Plans</h1>"
        "<div>Before PDF</div>"
        '<object data="data:application/pdf;base64,BBBB" type="application/pdf">'
        "</object>"
        "<div>After PDF</div>"
    )
    return [
        make_note(
            "All iCloud",
            "Notes",
            "Gate Note",
            note_id="note-gate",
            body_html=image_html,
            plaintext="Gate Note\nOak gate 900mm\nAfter image",
            attachments=[{"name": "gate.png", "id": "att-img", "content_identifier": "cid-img", "url": "file:///gate.png"}],
            modified="2026-12-23T10:00:00Z",
            account_id="acct-icloud",
            folder_id="f-nested",
        ),
        make_note(
            "All iCloud",
            "Notes",
            "Plans",
            note_id="note-plans",
            body_html=pdf_html,
            plaintext="Plans\nBefore PDF\nAfter PDF",
            attachments=[{"name": "plans.pdf", "id": "att-pdf", "content_identifier": "cid-pdf", "url": "file:///plans.pdf"}],
            modified="2026-12-22T10:00:00Z",
            account_id="acct-icloud",
            folder_id="f-nested",
        ),
    ]


def _seed_attachment_state(state_path: Path) -> None:
    accounts = [{"name": "All iCloud", "id": "acct-icloud"}]
    folders = [
        make_folder("All iCloud", "Notes", folder_id="f-notes", account_id="acct-icloud"),
        make_folder(
            "All iCloud",
            "Nested",
            folder_id="f-nested",
            account_id="acct-icloud",
            parent_id="f-notes",
        ),
        make_folder(
            "All iCloud",
            "Recently Deleted",
            folder_id="f-deleted",
            account_id="acct-icloud",
        ),
    ]
    notes = _attachment_fixture_notes()
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))


def test_attachment_parser_preserves_markup_and_view_hides_raw_data() -> None:
    raw = (
        "<h1>Gate Note</h1>"
        "<div>Oak gate 900mm</div>"
        '<img src="data:image/png;base64,AAAA">'
        "<div>After image</div>"
    )
    attachments = [{"name": "gate.png", "id": "att-img"}]
    parsed = parse_attachment_body(
        raw,
        title="Gate Note",
        attachments=attachments,
        attachment_count=1,
    )
    assert segment_texts(parsed) == ["Oak gate 900mm", "After image"]
    view = attachment_view(parsed)
    serialized = json.dumps(view)
    assert "AAAA" not in serialized
    assert "data:image" not in serialized
    assert view["segments"] == [
        {"id": 0, "text": "Oak gate 900mm"},
        {"id": 1, "text": "After image"},
    ]
    assert view["attachments"][0]["label"] == "[Image: gate.png]"

    edited = render_attachment_body(parsed, ["Oak gate 950mm\nExtra line", "After image"])
    assert edited.count("<img") == 1
    assert '<img src="data:image/png;base64,AAAA">' in edited
    assert "Oak gate 950mm" in edited
    assert "Extra line" in edited
    reparsed = parse_attachment_body(
        edited,
        title="Gate Note",
        attachments=attachments,
        attachment_count=1,
    )
    assert reparsed.attachment_raws == parsed.attachment_raws
    assert segment_texts(reparsed) == ["Oak gate 950mm\nExtra line", "After image"]

    # Adding text before/after an attachment keeps its exact inline position.
    before_only = render_attachment_body(parsed, ["Oak gate 900mm", "New note after"])
    assert "New note after" in before_only
    assert before_only.index("<img") < before_only.index("New note after")

    # PDF objects are protected too.
    pdf_raw = (
        "<h1>Plans</h1><div>Before</div>"
        '<object data="data:application/pdf;base64,BBBB" type="application/pdf"></object>'
        "<div>After</div>"
    )
    pdf_parsed = parse_attachment_body(
        pdf_raw,
        title="Plans",
        attachments=[{"name": "plans.pdf", "id": "att-pdf"}],
        attachment_count=1,
    )
    assert segment_texts(pdf_parsed) == ["Before", "After"]
    assert attachment_view(pdf_parsed)["attachments"][0]["label"] == "[PDF: plans.pdf]"
    pdf_edited = render_attachment_body(pdf_parsed, ["Before edited", "After"])
    assert "BBBB" in pdf_edited
    assert "Before edited" in pdf_edited

    with pytest.raises(AttachmentEditError, match="matched safely"):
        parse_attachment_body(
            "<h1>No Markup</h1><div>text</div>",
            title="No Markup",
            attachments=[{"name": "x.png"}],
            attachment_count=1,
        )

    # Real Notes AppleScript can expose an empty/placeholder attachment URL.
    # Those notes must remain read-only even when the tag count matches.
    for unverifiable in (
        '<img style="max-width: 100%;" src="data:image/png;base64,(null)"/>',
        '<img src="data:image/png;base64,">',
        '<img src="cid:ABC@icloud.apple.com">',
        '<object data="cid:PDF@icloud.apple.com" type="application/pdf"></object>',
        '<img alt="missing src">',
    ):
        with pytest.raises(AttachmentEditError, match="verifiable embedded payload"):
            parse_attachment_body(
                f"<h1>Gate Note</h1><div>Before</div>{unverifiable}<div>After</div>",
                title="Gate Note",
                attachments=[{"name": "gate.png", "id": "att-img"}],
                attachment_count=1,
            )


def test_folder_notes_query_is_direct_account_aggregate_and_ordered(tmp_path: Path) -> None:
    accounts, folders = _tree_folders()
    notes = [
        make_note(
            "All iCloud",
            "Notes",
            "Top note",
            note_id="n-top",
            body_html="<h1>Top note</h1><div>hello</div>",
            plaintext="Top note\nhello",
            modified="2026-12-23T10:00:00Z",
            account_id="acct-icloud",
            folder_id="f-notes",
        ),
        make_note(
            "All iCloud",
            "Hall",
            "Nested note",
            note_id="n-hall",
            body_html="<h1>Nested note</h1><div>nested</div>",
            plaintext="Nested note\nnested",
            modified="2026-12-24T10:00:00Z",
            account_id="acct-icloud",
            folder_id="f-hall",
        ),
        make_note(
            "All iCloud",
            "Login",
            "Deep note",
            note_id="n-deep",
            body_html="<h1>Deep note</h1><div>deep</div>",
            plaintext="Deep note\ndeep",
            modified="2026-12-22T10:00:00Z",
            account_id="acct-icloud",
            folder_id="f-login",
        ),
        make_note(
            "All iCloud",
            "Recently Deleted",
            "Deleted",
            note_id="n-deleted",
            body_html="<div>deleted</div>",
            plaintext="deleted",
            account_id="acct-icloud",
            folder_id="f-deleted",
        ),
    ]
    db_path = tmp_path / "app.db"
    sync_notes_keyword_index(
        notes,
        db_path=db_path,
        folders=folders,
        accounts=accounts,
    )
    direct = list_folder_notes(
        account_id="acct-icloud",
        folder_id="f-notes",
        db_path=db_path,
    )
    assert [n["id"] for n in direct["notes"]] == ["n-top"]
    assert direct["notes"][0]["folder_path"] == "/Notes"
    assert direct["total_count"] == 1

    nested = list_folder_notes(
        account_id="acct-icloud",
        folder_id="f-login",
        db_path=db_path,
    )
    assert [n["id"] for n in nested["notes"]] == ["n-deep"]
    assert nested["notes"][0]["folder_path"] == "/Personal/Jobs/Company/Login"

    account_all = list_folder_notes(account_id="acct-icloud", db_path=db_path)
    assert [n["id"] for n in account_all["notes"]] == [
        "n-hall",
        "n-top",
        "n-deep",
    ]
    assert account_all["total_count"] == 3
    assert "n-deleted" not in {n["id"] for n in account_all["notes"]}

    detail = get_mirrored_note("n-deep", db_path=db_path)
    assert detail and detail["folder_path"] == "/Personal/Jobs/Company/Login"


def test_attachment_edit_proposal_approval_view_and_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ATTACHMENT_EDITS_ENABLED", "1")
    state_path = tmp_path / "state.json"
    _seed_attachment_state(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        view = get_attachment_edit_view("note-gate", db_path=db_path, client=client)
        assert [s["text"] for s in view["segments"]] == [
            "Oak gate 900mm",
            "After image",
        ]
        assert view["attachments"][0]["label"] == "[Image: gate.png]"
        assert "AAAA" not in json.dumps(view)
        assert view["attachment_count"] == 1

        proposal = create_note_update_proposal(
            "note-gate",
            "",
            mode="attachment_text",
            segments=[
                {"id": 0, "text": "Oak gate 950mm\nAdded measurement"},
                {"id": 1, "text": "After image updated"},
            ],
            base_sha256=view["base_sha256"],
            db_path=db_path,
            client=client,
        )
        assert proposal["mode"] == "attachment_text"
        assert proposal["attachments_unchanged"] is True
        assert proposal["attachments"][0]["label"] == "[Image: gate.png]"
        assert "Oak gate 950mm" in proposal["final_content"]
        assert "AAAA" not in json.dumps(proposal)
        assert proposal["text_before"].count("[Image: gate.png]") == 1
        assert proposal["final_content"].count("[Image: gate.png]") == 1

        before = read_state(state_path)
        original = next(n for n in before["notes"] if n["id"] == "note-gate")
        outcome = decide_note_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            client=client,
        )
        assert outcome["status"] == "executed"
        assert outcome["note_id"] == "note-gate"
        snapshot_path = db_path.parent / "note_snapshots" / outcome["snapshot"]
        assert snapshot_path.is_file()
        assert (snapshot_path.stat().st_mode & 0o777) == 0o600
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        assert snapshot["raw_body_html"] == original["body_html"]
        assert snapshot["attachments"][0]["name"] == "gate.png"

        after = read_state(state_path)
        updated = next(n for n in after["notes"] if n["id"] == "note-gate")
        assert updated["title"] == "Gate Note"
        assert updated["attachments"] == original["attachments"]
        assert updated["attachments"][0]["id"] == "att-img"
        assert updated["body_html"].count("<img") == 1
        assert '<img src="data:image/png;base64,AAAA">' in updated["body_html"]
        assert updated["body_html"].index("<img") < updated["body_html"].index(
            "After image updated"
        )
        assert "Oak gate 950mm" in updated["body_html"]
        assert "Added measurement" in updated["body_html"]
        assert list_pending_note_proposals(db_path=db_path) == []

        # Replay is refused.
        with pytest.raises(RuntimeError, match="cannot be modified or replayed"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
    finally:
        client.close()


def test_attachment_edit_blocks_note_without_attachments_and_stale_or_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ATTACHMENT_EDITS_ENABLED", "1")
    state_path = tmp_path / "state.json"
    _seed_attachment_state(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        # Non-attachment notes reject attachment mode, and attachments reject replace.
        accounts = [{"name": "All iCloud", "id": "acct-icloud"}]
        state = read_state(state_path)
        state["notes"].append(
            make_note(
                "All iCloud",
                "Notes",
                "Plain",
                note_id="note-plain",
                body_html="<h1>Plain</h1><div>plain text</div>",
                plaintext="Plain\nplain text",
                account_id="acct-icloud",
                folder_id="f-notes",
            )
        )
        write_state(state_path, state)
        with pytest.raises(ValueError, match="no attachments"):
            create_note_update_proposal(
                "note-plain",
                "",
                mode="attachment_text",
                segments=[{"id": 0, "text": "x"}],
                base_sha256="x",
                db_path=db_path,
                client=client,
            )
        with pytest.raises(ValueError, match="attachments"):
            create_note_update_proposal(
                "note-gate",
                "Replacement",
                db_path=db_path,
                client=client,
            )

        view = get_attachment_edit_view("note-gate", db_path=db_path, client=client)
        with pytest.raises(ValueError, match="No text changes"):
            create_note_update_proposal(
                "note-gate",
                "",
                mode="attachment_text",
                segments=[
                    {"id": 0, "text": "Oak gate 900mm"},
                    {"id": 1, "text": "After image"},
                ],
                base_sha256=view["base_sha256"],
                db_path=db_path,
                client=client,
            )
        with pytest.raises(RuntimeError, match="changed after"):
            create_note_update_proposal(
                "note-gate",
                "",
                mode="attachment_text",
                segments=[
                    {"id": 0, "text": "Changed"},
                    {"id": 1, "text": "After image"},
                ],
                base_sha256="stale",
                db_path=db_path,
                client=client,
            )

        proposal = create_note_update_proposal(
            "note-gate",
            "",
            mode="attachment_text",
            segments=[
                {"id": 0, "text": "Oak gate 900mm"},
                {"id": 1, "text": "After image edited"},
            ],
            base_sha256=view["base_sha256"],
            db_path=db_path,
            client=client,
        )
        state = read_state(state_path)
        for note in state["notes"]:
            if note["id"] == "note-gate":
                note["modified"] = "2026-12-25T10:00:00Z"
                note["body_html"] = note["body_html"].replace(
                    "After image", "External change"
                )
        write_state(state_path, state)
        with pytest.raises(RuntimeError, match="changed after"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        # A stale refusal before write keeps the proposal pending for reject.
        assert any(
            item["id"] == proposal["id"]
            for item in list_pending_note_proposals(db_path=db_path)
        )
    finally:
        client.close()


def test_attachment_edit_rolls_back_after_readback_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SB_NOTES_ATTACHMENT_EDITS_ENABLED", "1")
    state_path = tmp_path / "state.json"
    _seed_attachment_state(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        view = get_attachment_edit_view("note-gate", db_path=db_path, client=client)
        proposal = create_note_update_proposal(
            "note-gate",
            "",
            mode="attachment_text",
            segments=[
                {"id": 0, "text": "Oak gate 900mm"},
                {"id": 1, "text": "After image edited"},
            ],
            base_sha256=view["base_sha256"],
            db_path=db_path,
            client=client,
        )
        state = read_state(state_path)
        original = next(n for n in state["notes"] if n["id"] == "note-gate")
        state["corrupt_next_replace"] = "drop_attachment"
        write_state(state_path, state)
        with pytest.raises(RuntimeError, match="restored and verified"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
        after = read_state(state_path)
        restored = next(n for n in after["notes"] if n["id"] == "note-gate")
        assert restored["body_html"] == original["body_html"]
        assert restored["attachments"] == original["attachments"]
        with get_connection(db_path) as conn:
            status = conn.execute(
                "SELECT status FROM approval_requests WHERE id = ?",
                (proposal["id"],),
            ).fetchone()["status"]
        assert status == "failed"
        assert list_pending_note_proposals(db_path=db_path) == []
        # A failed proposal cannot be replayed.
        with pytest.raises(RuntimeError, match="cannot be modified or replayed"):
            decide_note_proposal(
                proposal["id"],
                approve=True,
                db_path=db_path,
                client=client,
            )
    finally:
        client.close()


def test_attachment_edits_disabled_by_default(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _seed_attachment_state(state_path)
    db_path = tmp_path / "app.db"
    client = NotesMCPClient(command=_command(state_path), timeout=5)
    try:
        view = get_attachment_edit_view("note-gate", db_path=db_path, client=client)
        with pytest.raises(ValueError, match="disabled"):
            create_note_update_proposal(
                "note-gate",
                "",
                mode="attachment_text",
                segments=[
                    {"id": 0, "text": "Oak gate 900mm"},
                    {"id": 1, "text": "After image edited"},
                ],
                base_sha256=view["base_sha256"],
                db_path=db_path,
                client=client,
            )
    finally:
        client.close()


def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [[1.0, 0.0] for _ in texts]


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_path: Path):
    db_path = tmp_path / "app.db"
    monkeypatch.setenv("SB_DB_PATH", str(db_path))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))
    monkeypatch.setenv("SB_NOTES_ENABLED", "1")
    monkeypatch.setenv("SB_NOTES_ATTACHMENT_EDITS_ENABLED", "1")
    monkeypatch.setenv("SB_NOTES_MCP_COMMAND", _command(state_path))
    monkeypatch.setenv("SB_NOTES_MCP_TIMEOUT_SECONDS", "10")
    reset_notes_client()
    real_sync = notes_service.sync_notes

    def sync_with_fake_embed(**kwargs):
        kwargs.setdefault("embed_fn", _fake_embed)
        return real_sync(**kwargs)

    monkeypatch.setattr(main, "sync_notes", sync_with_fake_embed)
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


def test_notes_tree_folder_notes_attachment_view_and_approval_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers,
) -> None:
    state_path = tmp_path / "state.json"
    _seed_attachment_state(state_path)
    _setup_env(tmp_path, monkeypatch, state_path)
    client_api = TestClient(main.app)
    try:
        refreshed = client_api.post("/api/notes/refresh", headers=auth_headers)
        assert refreshed.status_code == 200
        status = client_api.get("/api/notes/status", headers=auth_headers).json()
        assert status["attachment_edits_enabled"] is True
        folders = status["folders"]
        nested = next(f for f in folders if f["name"] == "Nested")
        assert nested["path"] == "/Notes/Nested"
        assert nested["parent_id"] == "f-notes"
        assert status["folder_tree"][0]["children"][0]["children"][0]["name"] == "Nested"

        folders_resp = client_api.get("/api/notes/folders", headers=auth_headers)
        assert folders_resp.status_code == 200
        assert any(
            folder["path"] == "/Notes/Nested"
            for folder in folders_resp.json()["folders"]
        )

        folder_notes = client_api.get(
            "/api/notes/folder-notes",
            params={"account_id": "acct-icloud", "folder_id": "f-nested"},
            headers=auth_headers,
        )
        assert folder_notes.status_code == 200
        data = folder_notes.json()
        assert {n["id"] for n in data["notes"]} == {"note-gate", "note-plans"}
        assert data["total_count"] == 2

        view_resp = client_api.get(
            "/api/notes/attachment-view",
            params={"note_id": "note-gate"},
            headers=auth_headers,
        )
        assert view_resp.status_code == 200
        view = view_resp.json()["view"]
        assert view["folder_path"] == "/Notes/Nested"
        assert "AAAA" not in json.dumps(view)
        assert view["attachments"][0]["label"] == "[Image: gate.png]"

        prop_resp = client_api.post(
            "/api/notes/note-gate/update-proposal",
            json={
                "mode": "attachment_text",
                "segments": [
                    {"id": 0, "text": "Oak gate 950mm"},
                    {"id": 1, "text": "After image updated"},
                ],
                "base_sha256": view["base_sha256"],
            },
            headers=auth_headers,
        )
        assert prop_resp.status_code == 200
        proposal = prop_resp.json()["proposal"]
        assert proposal["mode"] == "attachment_text"
        assert "AAAA" not in json.dumps(proposal)
        assert "iCloud" in proposal["target_display"]
        assert "/Notes/Nested" in proposal["target_display"]

        pending = client_api.get("/api/notes/proposals", headers=auth_headers).json()
        assert [item["id"] for item in pending["proposals"]] == [proposal["id"]]

        decide = client_api.post(
            f"/api/notes/proposals/{proposal['id']}/decide",
            json={"approve": True},
            headers=auth_headers,
        )
        assert decide.status_code == 200
        assert decide.json()["status"] == "executed"
        note = next(
            n for n in read_state(state_path)["notes"] if n["id"] == "note-gate"
        )
        assert note["body_html"].count("<img") == 1
        assert "Oak gate 950mm" in note["body_html"]
    finally:
        client_api.close()
        reset_notes_client()
