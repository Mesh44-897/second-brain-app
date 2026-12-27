"""Local stdio MCP server for Apple Notes (macOS AppleScript backend).

Run with ``python -m backend.notes_server``. It implements a small subset of
MCP over newline-delimited JSON-RPC 2.0 and exposes typed Apple Notes tools:

- ``status``: accounts/folders and note counts (read-only)
- ``export_notes``: all accounts/folders/notes for mirror sync (read-only)
- ``get_note``: fetch one live note with inline base64 stripped (read-only)
- ``get_note_raw``: fetch one live note including raw attachment markup for
  local attachment-safe edit planning (never sent to the browser)
- ``create_note`` / ``update_note`` / ``replace_note_html`` / ``delete_note``
  (approval-gated writes; delete moves to Recently Deleted or a Second Brain
  Trash folder, never permanently deletes)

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

from backend.notes_text import html_to_text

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
        "name": "get_note_raw",
        "description": "Fetch one live note including raw attachment HTML for local server-side safe edits.",
        "inputSchema": {
            "type": "object",
            "properties": {"note_id": {"type": "string"}},
            "required": ["note_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_notes_text",
        "description": "Extract stripped searchable text for multiple live notes (read-only, no base64 returned).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                }
            },
            "required": ["note_ids"],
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
        "name": "replace_note_html",
        "description": "Replace a note body with server-verified raw HTML while preserving its attachment count.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note_id": {"type": "string"},
                "html_body": {"type": "string"},
                "expected_attachment_count": {"type": "integer"},
            },
            "required": ["note_id", "html_body", "expected_attachment_count"],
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

on noteRecord(props, acctName, acctId, folderName, folderId, noteError, bodyValue, plainValue, isProtectedText, isSharedText)
    set noteId to my cleanText(id of props)
    set noteTitle to my cleanText(name of props)
    set createdText to my cleanText((creation date of props) as «class isot» as string)
    set modifiedText to my cleanText((modification date of props) as «class isot» as string)
    return "N" & FS & noteId & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & noteTitle & FS & createdText & FS & modifiedText & FS & isProtectedText & FS & isSharedText & FS & bodyValue & FS & plainValue & FS & noteError & RS
end noteRecord

on attachmentRecords(noteRef, noteId)
    set outText to ""
    set attCount to 0
    set attNames to {}
    set attIds to {}
    set attCids to {}
    set attUrls to {}
    tell application "Notes"
        try
            set atts to attachments of noteRef
            set attCount to count of atts
        on error
            return ""
        end try
        if attCount is 0 then return ""
        try
            set attNames to name of every attachment of noteRef
        end try
        try
            set attIds to id of every attachment of noteRef
        end try
        try
            set attCids to content identifier of every attachment of noteRef
        end try
        try
            set attUrls to URL of every attachment of noteRef
        end try
    end tell
    repeat with i from 1 to attCount
        set attName to "unknown"
        if (count of attNames) >= i then
            set maybeName to my cleanText(item i of attNames)
            if maybeName is not "" then set attName to maybeName
        end if
        set attId to ""
        if (count of attIds) >= i then set attId to my cleanText(item i of attIds)
        set attCid to ""
        if (count of attCids) >= i then set attCid to my cleanText(item i of attCids)
        set attUrl to ""
        if (count of attUrls) >= i then set attUrl to my cleanText(item i of attUrls)
        set outText to outText & "T" & FS & noteId & FS & attName & FS & attId & FS & attCid & FS & attUrl & RS
    end repeat
    return outText
end attachmentRecords
"""


EXPORT_SCRIPT = _applescript_header() + """
property pSeenNoteIds : "|"
property pLockedIds : "|"
property pSeenFolderIds : "|"

on bulkAttachmentRecords(noteRef, noteId)
    set outText to ""
    set attCount to 0
    set attNames to {}
    set attIds to {}
    set attCids to {}
    set attUrls to {}
    tell application "Notes"
        set atts to {}
        try
            set atts to attachments of noteRef
        on error errMsg number errNum
            return "E" & FS & noteId & FS & ("attachment list error " & errNum & ": " & errMsg) & RS
        end try
        set attCount to count of atts
        if attCount is 0 then return ""
        try
            set attNames to name of every attachment of noteRef
        end try
        try
            set attIds to id of every attachment of noteRef
        end try
        try
            set attCids to content identifier of every attachment of noteRef
        end try
        try
            set attUrls to URL of every attachment of noteRef
        end try
    end tell
    repeat with i from 1 to attCount
        set attName to "unknown"
        if (count of attNames) >= i then
            set maybeName to my cleanText(item i of attNames)
            if maybeName is not "" then set attName to maybeName
        end if
        set attId to ""
        if (count of attIds) >= i then set attId to my cleanText(item i of attIds)
        set attCid to ""
        if (count of attCids) >= i then set attCid to my cleanText(item i of attCids)
        set attUrl to ""
        if (count of attUrls) >= i then set attUrl to my cleanText(item i of attUrls)
        set outText to outText & "T" & FS & noteId & FS & attName & FS & attId & FS & attCid & FS & attUrl & RS
    end repeat
    return outText
end bulkAttachmentRecords

on processFolderHierarchy(f, folderName, folderId, parentId, acctName, acctId, fileRef)
    tell application "Notes"
        set folderMarker to "|" & acctId & "|" & folderId & "|"
        if pSeenFolderIds contains folderMarker then return
        set pSeenFolderIds to pSeenFolderIds & folderMarker
        -- Prefer Notes' own container relationship so flat account folder
        -- listings and recursive listings always produce the same parent.
        try
            set containerId to my cleanText(id of (container of f))
            if containerId is not "" then set parentId to containerId
        end try
        set noteRefs to notes of f
        set noteCount to count of noteRefs
        -- Write the folder record first so empty folders and parent chains are
        -- always present, including folders with no direct notes.
        write ("F" & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & parentId & FS & (noteCount as text) & RS) to fileRef as «class utf8»
        if noteCount > 0 then
            -- Notes' password-protected property is reliably available only
            -- through a whose-filter; direct property access fails -1700.
            try
                repeat with lockedNote in (notes of f whose password protected is true)
                    set lockedId to my cleanText(id of lockedNote)
                    if pLockedIds does not contain ("|" & lockedId & "|") then
                        set pLockedIds to pLockedIds & lockedId & "|"
                    end if
                end repeat
            end try
            -- Fetch list properties in bulk (one AppleEvent per property per
            -- folder) instead of per note; per-note events made large libraries
            -- exceed the MCP timeout.
            set ids to {}
            set names to {}
            set cdates to {}
            set mdates to {}
            set shs to {}
            set attLists to {}
            set plains to {}
            try
                set ids to id of every note of f
            end try
            try
                set names to name of every note of f
            end try
            try
                set cdates to creation date of every note of f
            end try
            try
                set mdates to modification date of every note of f
            end try
            try
                set shs to shared of every note of f
            end try
            try
                set attLists to attachments of every note of f
            end try
            try
                set plains to plaintext of every note of f
            end try
            repeat with idx from 1 to noteCount
                set noteId to my cleanText(item idx of ids)
                if noteId is not "" then
                    set marker to "|" & noteId & "|"
                    if pSeenNoteIds does not contain marker then
                        set pSeenNoteIds to pSeenNoteIds & marker
                        set noteError to ""
                        set noteTitle to ""
                        try
                            if (count of names) >= idx then set noteTitle to my cleanText(item idx of names)
                        end try
                        if noteTitle is "" then
                            try
                                set noteTitle to my cleanText(name of (item idx of noteRefs))
                            end try
                        end if
                        set createdText to ""
                        try
                            if (count of cdates) >= idx then
                                set d to item idx of cdates
                                set createdText to my cleanText((d as «class isot» as string))
                            end if
                        end try
                        set modifiedText to ""
                        try
                            if (count of mdates) >= idx then
                                set d to item idx of mdates
                                set modifiedText to my cleanText((d as «class isot» as string))
                            end if
                        end try
                        set isProtected to false
                        set isProtectedText to "false"
                        if pLockedIds contains ("|" & noteId & "|") then
                            set isProtected to true
                            set isProtectedText to "true"
                        end if
                        set isSharedText to "false"
                        try
                            if (count of shs) >= idx then
                                if ((item idx of shs) as boolean) then set isSharedText to "true"
                            end if
                        end try
                        set atts to {}
                        try
                            if (count of attLists) >= idx then
                                set atts to item idx of attLists
                            end if
                        end try
                        if class of atts is not list then set atts to {}
                        set attCount to count of atts
                        set bodyValue to ""
                        set plainValue to ""
                        if not isProtected then
                            -- Avoid dragging inline base64 images over AppleScript
                            -- events. Notes with attachments stay flagged and
                            -- searchable through their plaintext; only small
                            -- attachment-free notes need the full HTML body.
                            if attCount is 0 then
                                try
                                    set bodyValue to my cleanText(body of (item idx of noteRefs))
                                on error errMsg number errNum
                                    set noteError to noteError & " body read error " & errNum & ": " & errMsg
                                end try
                            end if
                            try
                                if (count of plains) >= idx then
                                    set plainValue to my cleanText(item idx of plains)
                                else
                                    set plainValue to my cleanText(plaintext of (item idx of noteRefs))
                                end if
                            on error errMsg number errNum
                                set noteError to noteError & " plain read error " & errNum & ": " & errMsg
                            end try
                        end if
                        write ("N" & FS & noteId & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & noteTitle & FS & createdText & FS & modifiedText & FS & isProtectedText & FS & isSharedText & FS & bodyValue & FS & plainValue & FS & noteError & RS) to fileRef as «class utf8»
                        if attCount > 0 then
                            try
                                write (my bulkAttachmentRecords(item idx of noteRefs, noteId)) to fileRef as «class utf8»
                            on error errMsg number errNum
                                write ("E" & FS & noteId & FS & ("attachment metadata error " & errNum & ": " & errMsg) & RS) to fileRef as «class utf8»
                            end try
                        end if
                    end if
                end if
            end repeat
        end if
        set subFolders to folders of f
        if (count of subFolders) > 0 then
            repeat with childFolder in subFolders
                set childName to my cleanText(name of childFolder)
                set childId to my cleanText(id of childFolder)
                my processFolderHierarchy(childFolder, childName, childId, folderId, acctName, acctId, fileRef)
            end repeat
        end if
    end tell
end processFolderHierarchy

on run argv
    set outPath to item 1 of argv
    set fileRef to open for access (POSIX file outPath) with write permission
    set eof fileRef to 0
    set pSeenNoteIds to "|"
    set pLockedIds to "|"
    set pSeenFolderIds to "|"
    with timeout of 7200 seconds
        tell application "Notes"
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                write ("A" & FS & acctName & FS & acctId & RS) to fileRef as «class utf8»
            end repeat
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                repeat with f in folders of acct
                    set folderName to my cleanText(name of f)
                    set folderId to my cleanText(id of f)
                    my processFolderHierarchy(f, folderName, folderId, acctId, acctName, acctId, fileRef)
                end repeat
            end repeat
        end tell
    end timeout
    close access fileRef
    return "OK"
end run
"""

STATUS_SCRIPT = _applescript_header() + """
property pSeenFolderIds : "|"

on statusFolders(folderList, acctName, acctId, parentId)
    set outText to ""
    tell application "Notes"
        repeat with f in folderList
            set folderName to my cleanText(name of f)
            set folderId to my cleanText(id of f)
            set folderMarker to "|" & acctId & "|" & folderId & "|"
            if pSeenFolderIds does not contain folderMarker then
                set pSeenFolderIds to pSeenFolderIds & folderMarker
                try
                    set containerId to my cleanText(id of (container of f))
                    if containerId is not "" then set parentId to containerId
                end try
                set fNoteCount to 0
                try
                    set fNoteCount to count of notes of f
                end try
                set outText to outText & "F" & FS & acctName & FS & acctId & FS & folderName & FS & folderId & FS & parentId & FS & (fNoteCount as text) & RS
                set subFolders to folders of f
                if (count of subFolders) > 0 then
                    set outText to outText & my statusFolders(subFolders, acctName, acctId, folderId)
                end if
            end if
        end repeat
    end tell
    return outText
end statusFolders

on run argv
    set outText to ""
    set pSeenFolderIds to "|"
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                set outText to outText & "A" & FS & acctName & FS & acctId & RS
            end repeat
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set acctId to my cleanText(id of acct)
                set outText to outText & my statusFolders(folders of acct, acctName, acctId, acctId)
            end repeat
        end tell
    end timeout
    return outText
end run
"""

GET_NOTE_SCRIPT = _applescript_header() + """
on run argv
    set targetId to item 1 of argv
    set outPath to item 2 of argv
    set fileRef to open for access (POSIX file outPath) with write permission
    set eof fileRef to 0
    set wasFound to false
    with timeout of 1200 seconds
        tell application "Notes"
            -- Resolve by native Notes identifier directly. Traversing every
            -- folder first took ~18s per note and made per-note text sync
            -- impractical.
            try
                set targetNote to note id targetId
                set wasFound to true
            on error
                set wasFound to false
            end try
            if wasFound then
                set noteError to ""
                set bodyValue to ""
                set plainValue to ""
                -- Fail closed: if protection cannot be checked, do not read
                -- the body.
                set isProtected to true
                try
                    if not ((password protected of targetNote) as boolean) then set isProtected to false
                on error
                    set isProtected to true
                end try
                set isProtectedText to "false"
                if isProtected then set isProtectedText to "true"
                set isSharedText to "false"
                try
                    if ((shared of targetNote) as boolean) then set isSharedText to "true"
                end try
                set acctName to ""
                set acctId to ""
                set folderName to ""
                set folderId to ""
                try
                    set noteFolder to container of targetNote
                    set folderName to my cleanText(name of noteFolder)
                    set folderId to my cleanText(id of noteFolder)
                    try
                        set noteAccount to container of noteFolder
                        set acctName to my cleanText(name of noteAccount)
                        set acctId to my cleanText(id of noteAccount)
                    end try
                end try
                if not isProtected then
                    try
                        set bodyValue to my cleanText(body of targetNote)
                        set plainValue to my cleanText(plaintext of targetNote)
                    on error errMsg number errNum
                        set noteError to noteError & " read error " & errNum & ": " & errMsg
                    end try
                end if
                write (my noteRecord(targetNote, acctName, acctId, folderName, folderId, noteError, bodyValue, plainValue, isProtectedText, isSharedText)) to fileRef as «class utf8»
                try
                    write (my attachmentRecords(targetNote, targetId)) to fileRef as «class utf8»
                end try
            end if
        end tell
    end timeout
    close access fileRef
    if wasFound then return "FOUND"
    return "MISSING"
end run
"""

GET_NOTES_TEXT_SCRIPT = _applescript_header() + """
on run argv
    set outDir to item 1 of argv
    with timeout of 1200 seconds
        tell application "Notes"
            repeat with argIndex from 2 to (count of argv)
                set targetId to item argIndex of argv
                set fileIndex to argIndex - 1
                set outPath to outDir & "/" & (fileIndex as text) & ".txt"
                set fileRef to open for access (POSIX file outPath) with write permission
                set eof fileRef to 0
                set found to false
                try
                    set targetNote to note id targetId
                    set found to true
                on error
                    set found to false
                end try
                if not found then
                    write ("M" & FS & targetId) to fileRef as «class utf8»
                else
                    set isProtected to true
                    try
                        if not ((password protected of targetNote) as boolean) then set isProtected to false
                    on error
                        set isProtected to true
                    end try
                    if isProtected then
                        write ("P" & FS & targetId) to fileRef as «class utf8»
                    else
                        try
                            set bodyValue to body of targetNote
                            if bodyValue is missing value then set bodyValue to ""
                            set plainValue to ""
                            if (bodyValue as text) is "" then
                                set plainValue to plaintext of targetNote
                                if plainValue is missing value then set plainValue to ""
                            end if
                            write ("N" & FS & targetId & FS & (bodyValue as text) & FS & (plainValue as text)) to fileRef as «class utf8»
                        on error errMsg number errNum
                            write ("E" & FS & targetId & FS & ("read error " & errNum & ": " & errMsg)) to fileRef as «class utf8»
                        end try
                    end if
                end if
                close access fileRef
            end repeat
        end tell
    end timeout
    return "OK"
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

on updateInFolders(folderList, targetId, htmlBody)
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
                    return "UPDATED"
                end if
            end repeat
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                set subResult to my updateInFolders(subFolders, targetId, htmlBody)
                if subResult is "UPDATED" then return subResult
            end if
        end repeat
    end tell
    return "MISSING"
end updateInFolders

on run argv
    set targetId to item 1 of argv
    set htmlBody to item 2 of argv
    set resultText to "MISSING"
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                set resultText to my updateInFolders(folders of acct, targetId, htmlBody)
                if resultText is "UPDATED" then exit repeat
            end repeat
        end tell
    end timeout
    return resultText
end run
"""


REPLACE_NOTE_HTML_SCRIPT = """
on cleanText(theValue)
    if theValue is missing value then return ""
    try
        return theValue as text
    on error
        return ""
    end try
end cleanText

on replaceInFolders(folderList, targetId, htmlBody, expectedAttCount)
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
                    set liveAttCount to count of attachments of n
                    if (liveAttCount as integer) is not (expectedAttCount as integer) then
                        error "Apple Note attachment count changed before body replacement."
                    end if
                    set body of n to htmlBody
                    return "UPDATED"
                end if
            end repeat
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                set subResult to my replaceInFolders(subFolders, targetId, htmlBody, expectedAttCount)
                if subResult is "UPDATED" then return subResult
            end if
        end repeat
    end tell
    return "MISSING"
end replaceInFolders

on run argv
    set targetId to item 1 of argv
    set htmlPath to item 2 of argv
    set expectedAttCount to item 3 of argv
    set htmlBody to read (POSIX file htmlPath) as «class utf8»
    set resultText to "MISSING"
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                set resultText to my replaceInFolders(folders of acct, targetId, htmlBody, expectedAttCount)
                if resultText is "UPDATED" then exit repeat
            end repeat
        end tell
    end timeout
    return resultText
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

on deleteInFolders(folderList, targetId, acctName)
    tell application "Notes"
        repeat with f in folderList
            set folderName to my cleanText(name of f)
            set hasTarget to false
            try
                set folderNoteIds to id of every note of f
                repeat with candidateId in folderNoteIds
                    if my cleanText(candidateId) is targetId then
                        set hasTarget to true
                        exit repeat
                    end if
                end repeat
            end try
            if hasTarget then
                if folderName is "Recently Deleted" or folderName is "Second Brain Trash" then
                    error "Note is already in " & folderName & "; refusing to delete permanently."
                end if
                set targetAcct to account acctName
                set destinationId to ""
                set destinationName to ""
                -- Prefer Apple's Recently Deleted folder (recoverable).
                repeat with candidate in folders of targetAcct
                    if my cleanText(name of candidate) is "Recently Deleted" then
                        set destinationId to my cleanText(id of candidate)
                        set destinationName to "Recently Deleted"
                        exit repeat
                    end if
                end repeat
                if destinationId is "" then
                    repeat with candidate in folders of targetAcct
                        if my cleanText(name of candidate) is "Second Brain Trash" then
                            set destinationId to my cleanText(id of candidate)
                            set destinationName to "Second Brain Trash"
                            exit repeat
                        end if
                    end repeat
                end if
                if destinationId is "" then
                    set createdTrash to make new folder at targetAcct with properties {name:"Second Brain Trash"}
                    set destinationId to my cleanText(id of createdTrash)
                    set destinationName to "Second Brain Trash"
                end if
                -- Resolve fresh object references after any folder creation.
                -- Holding a loop-variable note reference fails with -1728
                -- ("Can't get item 1 of every note of folder id ...").
                set destFolder to first folder of targetAcct whose id is destinationId
                set noteRef to first note of f whose id is targetId
                move noteRef to destFolder
                return destinationName
            end if
            set subFolders to folders of f
            if (count of subFolders) > 0 then
                set subResult to my deleteInFolders(subFolders, targetId, acctName)
                if subResult is not "" then return subResult
            end if
        end repeat
    end tell
    return ""
end deleteInFolders

on run argv
    set targetId to item 1 of argv
    set resultText to ""
    with timeout of 600 seconds
        tell application "Notes"
            repeat with acct in accounts
                set acctName to my cleanText(name of acct)
                set resultText to my deleteInFolders(folders of acct, targetId, acctName)
                if resultText is not "" then exit repeat
            end repeat
        end tell
    end timeout
    return resultText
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


def _parse_records(raw: str, *, strip_data_urls: bool = True) -> dict[str, Any]:
    accounts: list[dict[str, Any]] = []
    folders: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    attachments_by_note: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, str]] = []
    seen_note_ids: set[str] = set()

    for record in raw.split(RECORD_SEP):
        if not record:
            continue
        fields = record.split(FIELD_SEP)
        kind = fields[0] if fields else ""
        if kind == "A" and len(fields) >= 3:
            accounts.append({"name": fields[1], "id": fields[2]})
        elif kind == "F" and len(fields) >= 6:
            if len(fields) >= 7:
                parent_id = fields[5]
                count_raw = fields[6]
            else:
                # Backward compatibility for older flat AppleScript records.
                parent_id = fields[2]
                count_raw = fields[5]
            try:
                count = int(count_raw)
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
                    "parent_id": parent_id,
                    "note_count": count,
                }
            )
        elif kind == "N" and len(fields) >= 14:
            note_id = fields[1]
            if not note_id or note_id in seen_note_ids:
                continue
            seen_note_ids.add(note_id)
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
                    "body_html": (
                        _strip_data_urls(raw_body) if strip_data_urls else raw_body
                    ),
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


def _parse_single(raw: str, *, strip_data_urls: bool = True) -> dict[str, Any]:
    parsed = _parse_records(raw, strip_data_urls=strip_data_urls)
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


def tool_get_note_raw(arguments: dict[str, Any]) -> dict[str, Any]:
    note_id = str(arguments.get("note_id") or "").strip()
    if not note_id:
        raise ValueError("note_id is required.")
    fd, out_path = tempfile.mkstemp(prefix="sb-notes-get-raw-", suffix=".txt")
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
    parsed = _parse_single(raw, strip_data_urls=False)
    return {"note": parsed["notes"][0]}


def tool_get_notes_text(arguments: dict[str, Any]) -> dict[str, Any]:
    raw_ids = arguments.get("note_ids")
    if not isinstance(raw_ids, list):
        raise ValueError("note_ids must be a list.")
    note_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in raw_ids:
        clean_id = str(raw_id or "").strip()
        if not clean_id or clean_id in seen:
            continue
        seen.add(clean_id)
        note_ids.append(clean_id)
    if not note_ids:
        return {"notes": [], "errors": []}
    if len(note_ids) > 500:
        raise ValueError("At most 500 note_ids may be read per request.")

    notes: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    chunk_size = 25
    for offset in range(0, len(note_ids), chunk_size):
        chunk = note_ids[offset : offset + chunk_size]
        with tempfile.TemporaryDirectory(prefix="sb-notes-text-") as tmp_dir:
            try:
                status = _run_applescript(GET_NOTES_TEXT_SCRIPT, [tmp_dir, *chunk])
            except Exception as exc:  # noqa: BLE001 - report per-note read failures
                for note_id in chunk:
                    errors.append({"note_id": note_id, "error": str(exc)})
                continue
            if status != "OK":
                for note_id in chunk:
                    errors.append(
                        {"note_id": note_id, "error": "Apple Notes text extraction failed."}
                    )
                continue
            for index, expected_id in enumerate(chunk, start=1):
                path = Path(tmp_dir) / f"{index}.txt"
                if not path.is_file():
                    errors.append(
                        {"note_id": expected_id, "error": "Apple Notes returned no text record."}
                    )
                    continue
                raw = path.read_text(encoding="utf-8", errors="replace")
                fields = raw.split(FIELD_SEP)
                kind = fields[0] if fields else ""
                note_id = fields[1] if len(fields) > 1 and fields[1] else expected_id
                if kind == "N":
                    body_html = fields[2] if len(fields) > 2 else ""
                    plaintext = fields[3] if len(fields) > 3 else ""
                    extracted = html_to_text(body_html).strip()
                    text = extracted or plaintext.strip()
                    notes.append(
                        {
                            "id": note_id,
                            "found": True,
                            "password_protected": False,
                            "text": text,
                            "error": "",
                        }
                    )
                elif kind == "P":
                    notes.append(
                        {
                            "id": note_id,
                            "found": True,
                            "password_protected": True,
                            "text": "",
                            "error": "",
                        }
                    )
                elif kind == "M":
                    errors.append({"note_id": note_id, "error": "Apple Note not found."})
                elif kind == "E":
                    detail = fields[2] if len(fields) > 2 else "Apple Note read error."
                    errors.append({"note_id": note_id, "error": detail})
                else:
                    errors.append(
                        {"note_id": note_id, "error": "Invalid Apple Notes text record."}
                    )
    return {"notes": notes, "errors": errors}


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


def tool_replace_note_html(arguments: dict[str, Any]) -> dict[str, Any]:
    note_id = str(arguments.get("note_id") or "").strip()
    html_body = str(arguments.get("html_body") or "")
    expected = arguments.get("expected_attachment_count")
    if not note_id:
        raise ValueError("note_id is required.")
    if not html_body:
        raise ValueError("html_body is required.")
    try:
        expected_count = int(expected)
    except (TypeError, ValueError) as exc:
        raise ValueError("expected_attachment_count is required.") from exc
    if expected_count < 0:
        raise ValueError("expected_attachment_count cannot be negative.")
    # Attachment bodies include inline base64 and can be far larger than the
    # macOS per-argument/ARG_MAX limits, so hand the HTML over via a private
    # temporary UTF-8 file that AppleScript reads directly.
    fd, html_path = tempfile.mkstemp(prefix="sb-notes-body-", suffix=".html")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(html_body)
        result = _run_applescript(
            REPLACE_NOTE_HTML_SCRIPT,
            [note_id, html_path, str(expected_count)],
        ).strip()
    finally:
        try:
            os.unlink(html_path)
        except OSError:
            pass
    if result != "UPDATED":
        raise RuntimeError("Apple Note not found.")
    return {"id": note_id, "expected_attachment_count": expected_count}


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
    if name == "get_note_raw":
        return tool_get_note_raw(arguments)
    if name == "get_notes_text":
        return tool_get_notes_text(arguments)
    if name == "create_note":
        return tool_create_note(arguments)
    if name == "update_note":
        return tool_update_note(arguments)
    if name == "replace_note_html":
        return tool_replace_note_html(arguments)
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
