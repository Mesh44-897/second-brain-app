from __future__ import annotations

import os
from pathlib import Path

import pytest

from backend import notes_server as ns


def _sample_raw() -> str:
    fields = lambda *values: ns.FIELD_SEP.join(str(v) for v in values)  # noqa: E731
    records = [
        fields("A", "iCloud", "acct-icloud"),
        fields("F", "iCloud", "acct-icloud", "Notes", "folder-notes", "2"),
        fields(
            "N",
            "note-1",
            "iCloud",
            "acct-icloud",
            "Notes",
            "folder-notes",
            "Garden Plans",
            "2026-12-01T09:00:00Z",
            "2026-12-21T10:00:00Z",
            "false",
            "false",
            '<h1>Garden Plans</h1><p>Use sheep wool.</p><img src="data:image/png;base64,AAAA">',
            "Garden Plans\nUse sheep wool.",
            "",
        ),
        fields("T", "note-1", "gate.png", "att-1", "cid-1", "file:///tmp/gate.png"),
        fields(
            "N",
            "note-2",
            "iCloud",
            "acct-icloud",
            "Notes",
            "folder-notes",
            "Locked Diary",
            "2026-12-01T09:00:00Z",
            "2026-12-22T10:00:00Z",
            "true",
            "false",
            "",
            "",
            "",
        ),
    ]
    return ns.RECORD_SEP.join(records)


def test_parse_records_and_strip_data_urls() -> None:
    raw_body = '<p>ok</p><img src="data:image/png;base64,AAAA">'
    stripped = ns._strip_data_urls(raw_body)
    assert "AAAA" not in stripped
    assert "data:" not in stripped
    assert "[inline image omitted]" in stripped
    assert stripped.startswith("<p>ok</p>")

    parsed = ns._parse_records(_sample_raw())
    assert parsed["accounts"] == [{"name": "iCloud", "id": "acct-icloud"}]
    assert len(parsed["folders"]) == 1
    assert parsed["folders"][0]["note_count"] == 2
    assert len(parsed["notes"]) == 2
    garden = parsed["notes"][0]
    assert garden["id"] == "note-1"
    assert garden["title"] == "Garden Plans"
    assert garden["has_attachments"] is True
    assert garden["attachment_count"] == 1
    assert garden["attachments"][0]["name"] == "gate.png"
    assert "AAAA" not in garden["body_html"]
    locked = parsed["notes"][1]
    assert locked["password_protected"] is True
    assert locked["title"] == "Locked Diary"


def test_parse_records_nested_folders_include_parent_and_empty_folders() -> None:
    fields = lambda *values: ns.FIELD_SEP.join(str(v) for v in values)  # noqa: E731
    raw = ns.RECORD_SEP.join(
        [
            fields("A", "All iCloud", "acct-icloud"),
            fields(
                "F",
                "All iCloud",
                "acct-icloud",
                "Notes",
                "folder-notes",
                "acct-icloud",
                "1",
            ),
            fields(
                "F",
                "All iCloud",
                "acct-icloud",
                "Hall",
                "folder-hall",
                "folder-notes",
                "0",
            ),
            fields(
                "F",
                "All iCloud",
                "acct-icloud",
                "Empty",
                "folder-empty",
                "acct-icloud",
                "0",
            ),
        ]
    )
    parsed = ns._parse_records(raw)
    by_id = {folder["id"]: folder for folder in parsed["folders"]}
    assert by_id["folder-notes"]["parent_id"] == "acct-icloud"
    assert by_id["folder-notes"]["note_count"] == 1
    assert by_id["folder-hall"]["parent_id"] == "folder-notes"
    assert by_id["folder-hall"]["note_count"] == 0
    assert by_id["folder-empty"]["parent_id"] == "acct-icloud"
    assert by_id["folder-empty"]["note_count"] == 0

    # Legacy flat folder records remain readable as account-root folders.
    legacy = ns._parse_records(_sample_raw())
    assert legacy["folders"][0]["parent_id"] == "acct-icloud"
    assert legacy["folders"][0]["note_count"] == 2


def test_parse_records_dedupes_duplicate_note_records() -> None:
    parsed = ns._parse_records(_sample_raw() + ns.RECORD_SEP + _sample_raw())
    assert [note["id"] for note in parsed["notes"]] == ["note-1", "note-2"]
    assert parsed["folders"][0]["note_count"] == 2


def test_read_scripts_avoid_notes_property_variable_collision() -> None:
    # Declaring a local variable named plaintext/body shadows Notes terminology
    # and makes AppleScript fail at runtime with "Can't set plaintext".
    for script in (ns.EXPORT_SCRIPT, ns.GET_NOTE_SCRIPT):
        assert "set plainValue" in script
        assert "set plainText to" not in script
        assert "set bodyValue" in script
        assert "set bodyText to" not in script
    # Bulk export uses Notes' whose-filter to collect locked note ids.
    assert "whose password protected is true" in ns.EXPORT_SCRIPT
    # Direct single-note lookup resolves the note id and checks protection in
    # one AppleEvent; it must fail closed and never traverse every folder.
    assert "note id targetId" in ns.GET_NOTE_SCRIPT
    assert "password protected of targetNote" in ns.GET_NOTE_SCRIPT
    assert "whose password protected is true" not in ns.GET_NOTE_SCRIPT
    assert "subFolders" not in ns.GET_NOTE_SCRIPT
    assert "read error " in ns.GET_NOTE_SCRIPT
    # Batch stripped-text extraction is read-only and fails closed for locked
    # notes without traversing folder trees.
    assert "note id targetId" in ns.GET_NOTES_TEXT_SCRIPT
    assert "password protected of targetNote" in ns.GET_NOTES_TEXT_SCRIPT
    assert "subFolders" not in ns.GET_NOTES_TEXT_SCRIPT
    assert "read error " in ns.GET_NOTES_TEXT_SCRIPT


def test_update_and_delete_scripts_return_results_without_mutating_refs() -> None:
    # Setting "contents of resultRef" fails at runtime with -10006 after the
    # note body has already changed, leaving the approval pending on error.
    for script in (ns.UPDATE_NOTE_SCRIPT, ns.DELETE_NOTE_SCRIPT):
        assert "resultRef" not in script
        assert "set contents of" not in script
    assert 'return "UPDATED"' in ns.UPDATE_NOTE_SCRIPT
    assert 'return "MISSING"' in ns.UPDATE_NOTE_SCRIPT
    assert "return destinationName" in ns.DELETE_NOTE_SCRIPT
    # Loop-variable note references became invalid after folder creation /
    # move attempts (-1728); resolve fresh note and destination refs by id.
    assert "set destFolder to first folder of targetAcct whose id is destinationId" in ns.DELETE_NOTE_SCRIPT
    assert "set noteRef to first note of f whose id is targetId" in ns.DELETE_NOTE_SCRIPT
    assert "move noteRef to destFolder" in ns.DELETE_NOTE_SCRIPT
    assert "move n to" not in ns.DELETE_NOTE_SCRIPT
    assert "contents of candidate" not in ns.DELETE_NOTE_SCRIPT
    # Attachment-safe writes read the body from a private UTF-8 file instead of
    # argv, because inline base64 bodies can exceed macOS argument limits.
    assert "read (POSIX file htmlPath) as «class utf8»" in ns.REPLACE_NOTE_HTML_SCRIPT
    assert "set htmlBody to item 2 of argv" not in ns.REPLACE_NOTE_HTML_SCRIPT
    for script in (ns.EXPORT_SCRIPT, ns.STATUS_SCRIPT):
        assert "subFolders" in script
        assert "container of f" in script


def test_tool_wrappers_use_argv_and_never_interpolate_note_text(
    monkeypatch,
) -> None:
    calls: list[tuple[str, list[str]]] = []
    replace_bodies: list[str] = []

    def fake_run(script: str, args: list[str] | None = None) -> str:
        args = list(args or [])
        calls.append((script, args))
        if script is ns.STATUS_SCRIPT:
            return ns.FIELD_SEP.join(["A", "iCloud", "acct-icloud"]) + ns.RECORD_SEP + (
                ns.FIELD_SEP.join(
                    ["F", "iCloud", "acct-icloud", "Notes", "folder-notes", "2"]
                )
            )
        if script is ns.EXPORT_SCRIPT:
            Path(args[0]).write_text(_sample_raw(), encoding="utf-8")
            return ""
        if script is ns.GET_NOTE_SCRIPT:
            Path(args[1]).write_text(_sample_raw(), encoding="utf-8")
            return "FOUND"
        if script is ns.CREATE_NOTE_SCRIPT:
            return "new-note-id"
        if script is ns.UPDATE_NOTE_SCRIPT:
            return "UPDATED"
        if script is ns.REPLACE_NOTE_HTML_SCRIPT:
            replace_bodies.append(Path(args[1]).read_text(encoding="utf-8"))
            return "UPDATED"
        if script is ns.DELETE_NOTE_SCRIPT:
            return "Recently Deleted"
        raise AssertionError("unexpected script")

    monkeypatch.setattr(ns, "_run_applescript", fake_run)

    status = ns.tool_status()
    assert status["accounts"] == [{"name": "iCloud", "id": "acct-icloud"}]
    assert status["counts"]["notes"] == 2

    exported = ns.tool_export_notes()
    assert exported["counts"]["notes"] == 2
    assert exported["counts"]["locked"] == 1
    assert exported["counts"]["attachments"] == 1
    assert len(exported["recently_deleted"]) == 0

    got = ns.tool_get_note({"note_id": "note-1"})
    assert got["note"]["id"] == "note-1"

    injection = 'Title"; tell application "Finder" to delete everything; --'
    created = ns.tool_create_note(
        {
            "account": "iCloud",
            "folder": "Notes",
            "folder_id": "folder-notes",
            "title": injection,
            "content": "First line\n<script>alert(1)</script>",
        }
    )
    assert created["id"] == "new-note-id"
    create_args = [args for script, args in calls if script is ns.CREATE_NOTE_SCRIPT][0]
    assert create_args[:3] == ["iCloud", "Notes", "folder-notes"]
    assert "<h1>" in create_args[3]
    assert "<script>" not in create_args[3]
    assert "&lt;script&gt;" in create_args[3]
    # Dynamic values are passed as argv, never embedded in the AppleScript.
    assert injection not in ns.CREATE_NOTE_SCRIPT

    got_raw = ns.tool_get_note_raw({"note_id": "note-1"})
    assert "data:image/png;base64,AAAA" in got_raw["note"]["body_html"]
    assert "AAAA" in got_raw["note"]["body_html"]

    big_html = (
        "<h1>Garden Plans</h1><div>Edited text</div>"
        '<img src="data:image/png;base64,' + ("A" * 400000) + '">'
    )
    replaced = ns.tool_replace_note_html(
        {
            "note_id": "note-1",
            "html_body": big_html,
            "expected_attachment_count": 1,
        }
    )
    assert replaced == {"id": "note-1", "expected_attachment_count": 1}
    replace_args = [
        args for script, args in calls if script is ns.REPLACE_NOTE_HTML_SCRIPT
    ][0]
    assert replace_args[0] == "note-1"
    assert replace_args[1].endswith(".html")
    assert replace_args[2] == "1"
    assert replace_bodies == [big_html]
    assert not Path(replace_args[1]).exists()

    updated = ns.tool_update_note(
        {"note_id": "note-1", "title": "Garden Plans", "content": "New body"}
    )
    assert updated == {"id": "note-1", "title": "Garden Plans"}
    update_args = [args for script, args in calls if script is ns.UPDATE_NOTE_SCRIPT][0]
    assert update_args[0] == "note-1"
    assert "New body" in update_args[1]

    deleted = ns.tool_delete_note({"note_id": "note-1"})
    assert deleted == {"id": "note-1", "destination": "Recently Deleted"}
    delete_args = [args for script, args in calls if script is ns.DELETE_NOTE_SCRIPT][0]
    assert delete_args == ["note-1"]

    # Safety invariants: delete tool never issues an AppleScript delete command
    # and only moves to recoverable destinations.
    delete_script = ns.DELETE_NOTE_SCRIPT.lower()
    assert "delete note" not in delete_script
    assert "move noteref to destfolder" in delete_script
    assert "recently deleted" in delete_script
    assert "second brain trash" in delete_script

    with pytest.raises(ValueError):
        ns.tool_create_note(
            {"account": "iCloud", "folder": "Notes", "title": "", "content": "x"}
        )
    with pytest.raises(ValueError):
        ns.tool_update_note({"note_id": "note-1", "title": "T", "content": "  "})
    with pytest.raises(ValueError):
        ns.tool_delete_note({"note_id": ""})
    with pytest.raises(ValueError):
        ns._dispatch_tool("unknown", {})



def test_get_notes_text_extracts_table_and_isolates_locked_and_errors(
    monkeypatch,
) -> None:
    fields = lambda *values: ns.FIELD_SEP.join(str(v) for v in values)  # noqa: E731
    calls: list[list[str]] = []

    def fake_run(script: str, args: list[str] | None = None) -> str:
        assert script is ns.GET_NOTES_TEXT_SCRIPT
        argv = list(args or [])
        calls.append(argv)
        out_dir = Path(argv[0])
        for index, note_id in enumerate(argv[1:], start=1):
            if note_id == "note-table":
                raw = fields(
                    "N",
                    note_id,
                    (
                        "<h1>Files</h1><table><tbody><tr>"
                        "<td><div>(Aegon)</div><div>40095877</div></td>"
                        "<td><div>Checked</div></td></tr></tbody></table>"
                        '<img src="data:image/png;base64,AAAA">'
                    ),
                    "fallback",
                )
            elif note_id == "note-locked":
                raw = fields("P", note_id)
            elif note_id == "note-missing":
                raw = fields("M", note_id)
            else:
                raw = fields("E", note_id, "read error -1728: unavailable")
            (out_dir / f"{index}.txt").write_text(raw, encoding="utf-8")
        return "OK"

    monkeypatch.setattr(ns, "_run_applescript", fake_run)
    result = ns.tool_get_notes_text(
        {
            "note_ids": [
                "note-table",
                "note-table",
                "note-locked",
                "note-missing",
                "note-error",
                "",
            ]
        }
    )
    assert len(calls) == 1
    assert calls[0][1:] == [
        "note-table",
        "note-locked",
        "note-missing",
        "note-error",
    ]
    notes_by_id = {item["id"]: item for item in result["notes"]}
    table = notes_by_id["note-table"]
    assert table["password_protected"] is False
    assert "(Aegon) 40095877 | Checked |" in table["text"]
    assert "base64" not in table["text"]
    assert "AAAA" not in table["text"]
    locked = notes_by_id["note-locked"]
    assert locked["password_protected"] is True
    assert locked["text"] == ""
    errors = {item["note_id"]: item["error"] for item in result["errors"]}
    assert "not found" in errors["note-missing"].lower()
    assert "read error" in errors["note-error"]

    with pytest.raises(ValueError):
        ns.tool_get_notes_text({"note_ids": "note-table"})
    assert ns.tool_get_notes_text({"note_ids": []}) == {"notes": [], "errors": []}
