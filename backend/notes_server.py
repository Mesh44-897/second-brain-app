"""Local stdio MCP server for Apple Notes (macOS AppleScript backend).

Run with ``python -m backend.notes_server``. It implements a small subset of
MCP over newline-delimited JSON-RPC 2.0 and exposes typed Apple Notes tools:

- ``status``: accounts/folders and note counts (read-only)
- ``export_notes``: all accounts/folders/notes for mirror sync (read-only)
- ``get_note``: fetch one live note (read-only)
- ``create_note`` / ``update_note`` / ``delete_note`` (approval-gated writes;
  delete moves to Recently Deleted or a Second Brain Trash folder, never
  permanently deletes)

All AppleScript receives dynamic values through ``argv`` (never string
interpolation) to avoid script injection. Note bodies are stripped of inline
base64 data URLs before leaving this process.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SERVER_NAME = "second-brain-apple-notes"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"
RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"

TOOLS = [
    {
        "name": "status",
        "description": "Return Apple Notes accounts, folders, and note counts.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "export_notes",
        "description": "Export all accounts, folders, and notes (read-only).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_note",
        "description": "Fetch one live note by its native Notes identifier.",
        "inputSchema": {
            "type": "object",
            "properties": {"note_id": {"type": "string"}},
            "required": ["note_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_note",
        "description": "Create a note in an existing account/folder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "folder": {"type": "string"},
                "folder_id": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["account", "folder", "title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_note",
        "description": "Replace the body of a note that has no attachments.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note_id": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["note_id", "title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_note",
        "description": "Move a note to Recently Deleted or Second Brain Trash.",
        "inputSchema": {
            "type": "object",
            "properties": {"note_id": {"type": "string"}},
            "required": ["note_id"],
            "additionalProperties": False,
        },
    },
]


def _applescript_header() -> str:
    return """
property RS : (ASCII character 30)
property FS : (ASCII character 31)

on cleanText(theValue)
    if theValue is missing value then return ""
    try
        return theValue as text
    on error
        return ""
    end try
end cleanText

on noteRecord(props, acctName, acctId, folderName, folderId, noteError, bodyText, plainText)
    set noteId to my cleanText(id of props)
    set noteTitle to my cleanText(name of props)
    set createdText to my cleanText((creation date of props) as «class isot» as string)
    set modifiedText to my cleanText((modification date of props) as «class isot» as string)
    set isProtected to my cleanText((|password protected| of props) as text)
    set isShared to my cleanText((shared of props) as text)
    return "N" & FS & noteId & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & noteTitle & FS & createdText & FS & modifiedText & FS & isProtected & FS & isShared & FS & bodyText & FS & plainText & FS & noteError & RS
end noteRecord

on attachmentRecords(noteId, atts)
    set outText to ""
    tell application "Notes"
        repeat with a in atts
            set attName to "unknown"
            try
                set maybeName to my cleanText(name of a)
                if maybeName is not "" then set attName to maybeName
            end try
            set attId to ""
            try
                set attId to my cleanText(id of a)
            end try
            set attCid to ""
            try
                set attCid to my cleanText(content identifier of a)
            end try
            set attUrl to ""
            try
                set attUrl to my cleanText(URL of a)
            end try
            set outText to outText & "T" & FS & noteId & FS & attName & FS & attId & FS & attCid & FS & attUrl & RS
        end repeat
    end tell
    return outText
end attachmentRecords
"""


EXPORT_SCRIPT = _applescript_header() + """
on folderOutput(folderList, acctName, acctId, fileRef)
    tell application "Notes"
        repeat with f in folderList
            set folderName to my cleanText(name of f)
            set folderId to my cleanText(id of f)
            set fNoteCount to 0
            try
                set fNoteCount to count of notes of f
            end try
            write ("F" & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & (fNoteCount as text) & RS) to fileRef as «class utf8»
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                my folderOutput(subFolders, acctName, acctId, fileRef)
            end if
            repeat with n in notes of f
                set props to {}
                try
                    set props to properties of n
                end try
                set noteError to ""
                set bodyText to ""
                set plainText to ""
                set isProtectedText to ""
                set isProtected to false
                try
                    set isProtectedText to my cleanText((|password protected| of props) as text)
                    set isProtected to (|password protected| of props as boolean)
                on error errMsg number errNum
                    set noteError to noteError & " property error " & errNum & ": " & errMsg
                end try
                if isProtected then
                    -- Never read locked note bodies.
                    set bodyText to ""
                    set plainText to ""
                else
                    try
                        set bodyText to my cleanText(body of props)
                        set plainText to my cleanText(plaintext of props)
                    on error errMsg number errNum
                        set noteError to noteError & " read error " & errNum & ": " & errMsg
                    end try
                end if
                set noteId to my cleanText(id of props)
                set acctRec to my noteRecord(props, acctName, acctId, folderName, folderId, noteError, bodyText, plainText)
                write acctRec to fileRef as «class utf8»
                try
                    set atts to attachments of n
                    if (count of atts) > 0 then
                        write (my attachmentRecords(noteId, atts)) to fileRef as «class utf8»
                    end if
                on error errMsg number errNum
                    write ("E" & FS & noteId & FS & ("attachment list error " & errNum & ": " & errMsg) & RS) to fileRef as «class utf8»
                end try
            end repeat
        end repeat
    end tell
end folderOutput

on run argv
    set outPath to item 1 of argv
    set fileRef to open for access (POSIX file outPath) with write permission
    set eof fileRef to 0
    with timeout of 7200 seconds
        tell application "Notes"
            set outText to ""
            set acctList to {}
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                write ("A" & FS & acctName & FS & acctId & RS) to fileRef as «class utf8»
                set end of acctList to {acctName, acctId}
            end repeat
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                my folderOutput(folders of acct, acctName, acctId, fileRef)
            end repeat
        end tell
    end timeout
    close access fileRef
    return "OK"
end run
"""


STATUS_SCRIPT = _applescript_header() + """
on folderStatus(folderList, acctName, acctId)
    set outText to ""
    tell application "Notes"
        repeat with f in folderList
            set folderName to my cleanText(name of f)
            set folderId to my cleanText(id of f)
            set fNoteCount to 0
            try
                set fNoteCount to count of notes of f
            end try
            set outText to outText & "F" & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & (fNoteCount as text) & RS
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                set outText to outText & my folderStatus(subFolders, acctName, acctId)
            end if
        end repeat
    end tell
    return outText
end folderStatus

on run argv
    set outText to ""
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                set outText to outText & "A" & FS & acctName & FS & acctId & RS
                set outText to outText & my folderStatus(folders of acct, acctName, acctId)
            end repeat
        end tell
    end timeout
    return outText
end run
"""


GET_NOTE_SCRIPT = _applescript_header() + """
on searchFolders(folderList, acctName, acctId, targetId, fileRef, foundRef)
    tell application "Notes"
        repeat with f in folderList
            set folderName to my cleanText(name of f)
            set folderId to my cleanText(id of f)
            repeat with n in notes of f
                try
                    set nId to my cleanText(id of n)
                on error
                    set nId to ""
                end try
                if nId is targetId then
                    set props to properties of n
                    set noteError to ""
                    set bodyText to ""
                    set plainText to ""
                    set isProtected to false
                    try
                        set isProtected to (|password protected| of props as boolean)
                    on error errMsg number errNum
                        set noteError to noteError & " property error " & errNum & ": " & errMsg
                    end try
                    if not isProtected then
                        try
                            set bodyText to my cleanText(body of props)
                            set plainText to my cleanText(plaintext of props)
                        on error errMsg number errNum
                            set noteError to noteError & " read error " & errNum & ": " & errMsg
                        end try
                    end if
                    write (my noteRecord(props, acctName, acctId, folderName, folderId, noteError, bodyText, plainText)) to fileRef as «class utf8»
                    try
                        set atts to attachments of n
                        if (count of atts) > 0 then
                            write (my attachmentRecords(targetId, atts)) to fileRef as «class utf8»
                        end if
                    end try
                    set contents of foundRef to true
                    return true
                end if
            end repeat
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                if my searchFolders(subFolders, acctName, acctId, targetId, fileRef, foundRef) then return true
            end if
        end repeat
    end tell
    return false
end searchFolders

on run argv
    set targetId to item 1 of argv
    set outPath to item 2 of argv
    set fileRef to open for access (POSIX file outPath) with write permission
    set eof fileRef to 0
    set foundRef to {false}
    with timeout of 1200 seconds
        tell application "Notes"
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                if my searchFolders(folders of acct, acctName, acctId, targetId, fileRef, foundRef) then exit repeat
            end repeat
        end tell
    end timeout
    close access fileRef
    if item 1 of foundRef then return "FOUND"
    return "MISSING"
end run
"""


CREATE_NOTE_SCRIPT = """
on cleanText(theValue)
    if theValue is missing value then return ""
    try
        return theValue as text
    on error
        return ""
    end try
end cleanText

on findFolderById(folderList, targetId)
    tell application "Notes"
        repeat with f in folderList
            if my cleanText(id of f) is targetId then return contents of f
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                set foundFolder to my findFolderById(subFolders, targetId)
                if foundFolder is not missing value then return foundFolder
            end if
        end repeat
    end tell
    return missing value
end findFolderById

on findFolderByName(folderList, targetName)
    tell application "Notes"
        repeat with f in folderList
            if my cleanText(name of f) is targetName then return contents of f
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                set foundFolder to my findFolderByName(subFolders, targetName)
                if foundFolder is not missing value then return foundFolder
            end if
        end repeat
    end tell
    return missing value
end findFolderByName

on run argv
    set acctName to item 1 of argv
    set folderName to item 2 of argv
    set folderId to item 3 of argv
    set htmlBody to item 4 of argv
    with timeout of 600 seconds
        tell application "Notes"
            set targetAcct to account acctName
            set targetFolder to missing value
            if folderId is not "" then
                set targetFolder to my findFolderById(folders of targetAcct, folderId)
            end if
            if targetFolder is missing value then
                set targetFolder to my findFolderByName(folders of targetAcct, folderName)
            end if
            if targetFolder is missing value then error "Apple Notes folder not found: " & folderName
            set newNote to make new note at targetFolder with properties {body:htmlBody}
            return id of newNote as text
        end tell
    end timeout
end run
"""


UPDATE_NOTE_SCRIPT = """
on cleanText(theValue)
    if theValue is missing value then return ""
    try
        return theValue as text
    on error
        return ""
    end try
end cleanText

on updateInFolders(folderList, targetId, htmlBody, resultRef)
    tell application "Notes"
        repeat with f in folderList
            repeat with n in notes of f
                try
                    set nId to my cleanText(id of n)
                on error
                    set nId to ""
                end try
                if nId is targetId then
                    if (password protected of n) is true then error "Locked Apple Notes cannot be edited by automation."
                    set atts to attachments of n
                    if (count of atts) > 0 then error "Note has attachments; full-body edits are blocked to avoid stripping images or PDFs."
                    set body of n to htmlBody
                    set contents of resultRef to "UPDATED"
                    return true
                end if
            end repeat
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                if my updateInFolders(subFolders, targetId, htmlBody, resultRef) then return true
            end if
        end repeat
    end tell
    return false
end updateInFolders

on run argv
    set targetId to item 1 of argv
    set htmlBody to item 2 of argv
    set resultRef to {"MISSING"}
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                if my updateInFolders(folders of acct, targetId, htmlBody, resultRef) then exit repeat
            end repeat
        end tell
    end timeout
    return item 1 of resultRef
end run
"""


DELETE_NOTE_SCRIPT = """
property RS : (ASCII character 30)
property FS : (ASCII character 31)

on cleanText(theValue)
    if theValue is missing value then return ""
    try
        return theValue as text
    on error
        return ""
    end try
end cleanText

on deleteInFolders(folderList, targetId, acctName, resultRef)
    tell application "Notes"
        repeat with f in folderList
            set folderName to my cleanText(name of f)
            repeat with n in notes of f
                try
                    set nId to my cleanText(id of n)
                on error
                    set nId to ""
                end try
                if nId is targetId then
                    if folderName is "Recently Deleted" or folderName is "Second Brain Trash" then
                        error "Note is already in " & folderName & "; refusing to delete permanently."
                    end if
                    set targetAcct to account acctName
                    set movedTo to ""
                    -- Prefer Apple's Recently Deleted folder (recoverable).
                    set recentlyDeleted to missing value
                    repeat with candidate in folders of targetAcct
                        if my cleanText(name of candidate) is "Recently Deleted" then
                            set recentlyDeleted to contents of candidate
                            exit repeat
                        end if
                    end repeat
                    if recentlyDeleted is not missing value then
                        try
                            move n to recentlyDeleted
                            set movedTo to "Recently Deleted"
                        on error
                            set movedTo to ""
                        end try
                    end if
                    if movedTo is "" then
                        set trashFolder to missing value
                        repeat with candidate in folders of targetAcct
                            if my cleanText(name of candidate) is "Second Brain Trash" then
                                set trashFolder to contents of candidate
                                exit repeat
                            end if
                        end repeat
                        if trashFolder is missing value then
                            set trashFolder to (make new folder at targetAcct with properties {name:"Second Brain Trash"})
                        end if
                        move n to trashFolder
                        set movedTo to "Second Brain Trash"
                    end if
                    set contents of resultRef to movedTo
                    return true
                end if
            end repeat
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                if my deleteInFolders(subFolders, targetId, acctName, resultRef) then return true
            end if
        end repeat
    end tell
    return false
end deleteInFolders

on run argv
    set targetId to item 1 of argv
    set resultRef to {""}
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                if my deleteInFolders(folders of acct, targetId, acctName, resultRef) then exit repeat
            end repeat
        end tell
    end timeout
    return item 1 of resultRef
end run
"""


def _run_applescript(script: str, args: list[str] | None = None) -> str:
    osascript = shutil.which("osascript")
    if not osascript:
        raise RuntimeError("osascript is not available on this Mac.")
    suffix = ".applescript"
    fd, script_path = tempfile.mkstemp(prefix="sb-notes-", suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(script)
        completed = subprocess.run(
            [osascript, script_path, *(args or [])],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=7300,
            check=False,
        )
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(detail or "AppleScript failed.")
    output = completed.stdout
    if output.endswith("\n"):
        output = output[:-1]
    return output


def _strip_data_urls(body: str) -> str:
    if not body:
        return ""
    return re.sub(
        r'(src\s*=\s*["\'])(data:[^"\']*)(["\'])',
        lambda m: f"{m.group(1)}[inline image omitted]{m.group(3)}",
        body,
        flags=re.IGNORECASE,
    )


def _parse_records(raw: str) -> dict[str, Any]:
    accounts: list[dict[str, Any]] = []
    folders: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    attachments_by_note: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, str]] = []

    for record in raw.split(RECORD_SEP):
        if not record:
            continue
        fields = record.split(FIELD_SEP)
        kind = fields[0] if fields else ""
        if kind == "A" and len(fields) >= 3:
            accounts.append({"name": fields[1], "id": fields[2]})
        elif kind == "F" and len(fields) >= 6:
            try:
                count = int(fields[5])
            except ValueError:
                count = 0
            folders.append(
                {
                    "account": fields[1],
                    "account_id": fields[2],
                    "name": fields[3],
                    "folder": fields[3],
                    "id": fields[4],
                    "folder_id": fields[4],
                    "note_count": count,
                }
            )
        elif kind == "N" and len(fields) >= 14:
            note_id = fields[1]
            raw_body = fields[11]
            attachments = attachments_by_note.setdefault(note_id, [])
            body_has_attachment_markup = bool(
                re.search(r"<(?:img|object|embed)\b", raw_body, flags=re.IGNORECASE)
            )
            note_error = fields[13].strip()
            if note_error:
                errors.append({"note_id": note_id, "error": note_error})
            notes.append(
                {
                    "id": note_id,
                    "account": fields[2],
                    "account_id": fields[3],
                    "folder": fields[4],
                    "folder_id": fields[5],
                    "title": fields[6],
                    "created": fields[7],
                    "modified": fields[8],
                    "password_protected": fields[9].strip().lower() == "true",
                    "shared": fields[10].strip().lower() == "true",
                    "body_html": _strip_data_urls(raw_body),
                    "plaintext": fields[12],
                    "attachments": attachments,
                    "body_has_attachment_markup": body_has_attachment_markup,
                    "error": note_error,
                }
            )
        elif kind == "T" and len(fields) >= 6:
            attachments_by_note.setdefault(fields[1], []).append(
                {
                    "name": fields[2],
                    "id": fields[3],
                    "content_identifier": fields[4],
                    "url": fields[5],
                }
            )
        elif kind == "E" and len(fields) >= 3:
            errors.append({"note_id": fields[1], "error": fields[2]})

    for note in notes:
        attachments = attachments_by_note.get(note["id"], [])
        note["attachments"] = attachments
        note["attachment_count"] = len(attachments)
        note["has_attachments"] = bool(
            attachments or note.get("body_has_attachment_markup")
        )
        note.pop("body_has_attachment_markup", None)

    return {
        "accounts": accounts,
        "folders": folders,
        "notes": notes,
        "errors": errors,
    }


def _parse_single(raw: str) -> dict[str, Any]:
    parsed = _parse_records(raw)
    if not parsed["notes"]:
        raise RuntimeError("Apple Note not found.")
    return parsed


def tool_status() -> dict[str, Any]:
    raw = _run_applescript(STATUS_SCRIPT)
    parsed = _parse_records(raw)
    accounts = parsed["accounts"]
    folders = parsed["folders"]
    return {
        "available": True,
        "accounts": accounts,
        "folders": folders,
        "recently_deleted": [
            {
                "account": folder["account"],
                "folder": folder["name"],
                "folder_id": folder["id"],
            }
            for folder in folders
            if folder["name"] == "Recently Deleted"
        ],
        "counts": {
            "accounts": len(accounts),
            "folders": len(folders),
            "notes": sum(folder["note_count"] for folder in folders),
        },
    }


def tool_export_notes() -> dict[str, Any]:
    fd, out_path = tempfile.mkstemp(prefix="sb-notes-export-", suffix=".txt")
    os.close(fd)
    try:
        _run_applescript(EXPORT_SCRIPT, [out_path])
        raw = Path(out_path).read_text(encoding="utf-8", errors="replace")
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass
    parsed = _parse_records(raw)
    notes = parsed["notes"]
    folders = parsed["folders"]
    recently_deleted = [
        {
            "account": folder["account"],
            "folder": folder["name"],
            "folder_id": folder["id"],
        }
        for folder in folders
        if folder["name"] == "Recently Deleted"
    ]
    return {
        "available": True,
        "accounts": parsed["accounts"],
        "folders": folders,
        "recently_deleted": recently_deleted,
        "notes": notes,
        "errors": parsed["errors"],
        "counts": {
            "accounts": len(parsed["accounts"]),
            "folders": len(folders),
            "notes": len(notes),
            "locked": sum(1 for note in notes if note["password_protected"]),
            "attachments": sum(note["attachment_count"] for note in notes),
        },
    }


def tool_get_note(arguments: dict[str, Any]) -> dict[str, Any]:
    note_id = str(arguments.get("note_id") or "").strip()
    if not note_id:
        raise ValueError("note_id is required.")
    fd, out_path = tempfile.mkstemp(prefix="sb-notes-get-", suffix=".txt")
    os.close(fd)
    try:
        status = _run_applescript(GET_NOTE_SCRIPT, [note_id, out_path])
        if status != "FOUND":
            raise RuntimeError("Apple Note not found.")
        raw = Path(out_path).read_text(encoding="utf-8", errors="replace")
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass
    parsed = _parse_single(raw)
    return {"note": parsed["notes"][0]}


def _content_to_html(title: str, content: str) -> str:
    escaped_title = html.escape(title.strip(), quote=False)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in normalized.split("\n"):
        if line.strip():
            lines.append(f"<div>{html.escape(line, quote=False)}</div>")
    body = "".join(lines) if lines else "<div></div>"
    return f"<h1>{escaped_title}</h1>{body}"


def tool_create_note(arguments: dict[str, Any]) -> dict[str, Any]:
    account = str(arguments.get("account") or "").strip()
    folder = str(arguments.get("folder") or "").strip()
    folder_id = str(arguments.get("folder_id") or "").strip()
    title = str(arguments.get("title") or "").strip()
    content = str(arguments.get("content") or "")
    if not account or not folder or not title:
        raise ValueError("account, folder, and title are required.")
    if not content.strip():
        raise ValueError("Note content cannot be empty.")
    html_body = _content_to_html(title, content)
    note_id = _run_applescript(
        CREATE_NOTE_SCRIPT,
        [account, folder, folder_id, html_body],
    ).strip()
    return {"id": note_id, "account": account, "folder": folder, "title": title}


def tool_update_note(arguments: dict[str, Any]) -> dict[str, Any]:
    note_id = str(arguments.get("note_id") or "").strip()
    title = str(arguments.get("title") or "").strip()
    content = str(arguments.get("content") or "")
    if not note_id or not title:
        raise ValueError("note_id and title are required.")
    if not content.strip():
        raise ValueError("Note content cannot be empty.")
    html_body = _content_to_html(title, content)
    result = _run_applescript(UPDATE_NOTE_SCRIPT, [note_id, html_body]).strip()
    if result != "UPDATED":
        raise RuntimeError("Apple Note not found.")
    return {"id": note_id, "title": title}


def tool_delete_note(arguments: dict[str, Any]) -> dict[str, Any]:
    note_id = str(arguments.get("note_id") or "").strip()
    if not note_id:
        raise ValueError("note_id is required.")
    destination = _run_applescript(DELETE_NOTE_SCRIPT, [note_id]).strip()
    if not destination:
        raise RuntimeError("Apple Note not found.")
    return {"id": note_id, "destination": destination}


def _dispatch_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "status":
        return tool_status()
    if name == "export_notes":
        return tool_export_notes()
    if name == "get_note":
        return tool_get_note(arguments)
    if name == "create_note":
        return tool_create_note(arguments)
    if name == "update_note":
        return tool_update_note(arguments)
    if name == "delete_note":
        return tool_delete_note(arguments)
    raise ValueError(f"Unknown tool: {name}")


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(
        json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    sys.stdout.flush()


def _handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            payload = _dispatch_tool(name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload, ensure_ascii=False),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001 - report tool failures to client
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
            )
            continue
        if not isinstance(message, dict):
            continue
        response = _handle_message(message)
        if response is not None:
            _send(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
