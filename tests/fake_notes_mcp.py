"""Deterministic fake stdin/stdout Apple Notes MCP server for tests.

Implements the small MCP subset used by ``backend.notes_mcp.NotesMCPClient``
over newline-delimited JSON-RPC 2.0. All state lives in a JSON file passed by
``--state`` so tests (and the browser E2E backend) can seed accounts, folders,
and notes and inspect mutations without touching real Apple Notes data.

Failure injection (written into the state JSON by tests):
- ``error_tool``: return an MCP tool error for that tool name.
- ``crash_tool`` + optional ``crash_once`` / ``crash_remaining``: exit the
  server process before replying, simulating a dropped MCP connection.
- ``delay_tool`` + ``delay_seconds`` + optional ``delay_once``: sleep before
  replying so tests can exercise client timeouts.
- ``bad_export_payload``: make ``export_notes`` return invalid text/JSON.
"""

from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.notes_text import html_to_text

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "fake-apple-notes"
SERVER_VERSION = "1.0.0"

TOOLS = [
    {"name": "status", "description": "Status", "inputSchema": {"type": "object"}},
    {"name": "export_notes", "description": "Export", "inputSchema": {"type": "object"}},
    {"name": "get_note", "description": "Get note", "inputSchema": {"type": "object"}},
    {"name": "get_note_raw", "description": "Get raw note", "inputSchema": {"type": "object"}},
    {
        "name": "get_notes_text",
        "description": "Extract stripped text for multiple notes",
        "inputSchema": {"type": "object"},
    },
    {"name": "create_note", "description": "Create note", "inputSchema": {"type": "object"}},
    {"name": "update_note", "description": "Update note", "inputSchema": {"type": "object"}},
    {"name": "replace_note_html", "description": "Replace note HTML", "inputSchema": {"type": "object"}},
    {"name": "delete_note", "description": "Delete note", "inputSchema": {"type": "object"}},
]


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _default_body_html(title: str, content: str) -> str:
    escaped_title = html.escape(title)
    parts = [f"<h1>{escaped_title}</h1>"]
    for line in content.replace("\r\n", "\n").split("\n"):
        if line.strip():
            parts.append(f"<div>{html.escape(line)}</div>")
    return "".join(parts) or "<div></div>"


def make_folder(
    account: str,
    name: str,
    *,
    folder_id: str | None = None,
    account_id: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    fid = folder_id or f"x-coredata://fake/ICFolder/{account}-{name}".replace(" ", "_")
    item = {
        "account": account,
        "account_id": account_id or f"acct-{account.lower()}",
        "name": name,
        "folder": name,
        "id": fid,
        "folder_id": fid,
        "parent_id": account_id or f"acct-{account.lower()}",
        "note_count": 0,
    }
    item.update(overrides)
    return item


def make_note(
    account: str,
    folder: str,
    title: str,
    *,
    note_id: str | None = None,
    body_html: str | None = None,
    plaintext: str | None = None,
    modified: str = "2026-12-20T10:00:00Z",
    created: str | None = None,
    password_protected: bool = False,
    shared: bool = False,
    attachments: list[dict[str, Any]] | None = None,
    account_id: str | None = None,
    folder_id: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    safe_slug = title.lower().replace(" ", "-")
    nid = note_id or f"x-coredata://fake/ICNote/{safe_slug}"
    atts = list(attachments or [])
    if body_html is None:
        body_html = "" if password_protected else _default_body_html(title, "")
    if plaintext is None:
        plaintext = "" if password_protected else title
    item = {
        "id": nid,
        "account": account,
        "account_id": account_id or f"acct-{account.lower()}",
        "folder": folder,
        "folder_id": folder_id
        or f"x-coredata://fake/ICFolder/{account}-{folder}".replace(" ", "_"),
        "title": title,
        "created": created or modified,
        "modified": modified,
        "password_protected": password_protected,
        "shared": shared,
        "body_html": body_html,
        "plaintext": plaintext,
        "attachments": atts,
        "attachment_count": len(atts),
        "has_attachments": bool(atts),
        "error": "",
    }
    item.update(overrides)
    return item


def make_state(
    accounts: list[dict[str, Any]] | None = None,
    folders: list[dict[str, Any]] | None = None,
    notes: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "accounts": list(accounts or []),
        "folders": list(folders or []),
        "notes": list(notes or []),
        "errors": [],
        "calls": [],
        "next_note_id": 1,
    }
    state.update(overrides)
    return state


def write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _derive_folders(state: dict[str, Any]) -> list[dict[str, Any]]:
    notes = state.get("notes") or []
    folders: list[dict[str, Any]] = []
    for folder in state.get("folders") or []:
        item = dict(folder)
        count = 0
        for note in notes:
            note_folder = note.get("folder_id") or note.get("folder")
            folder_id = item.get("id") or item.get("folder_id") or item.get("folder")
            folder_name = item.get("name") or item.get("folder")
            if (
                note.get("account") == item.get("account")
                and (
                    (note.get("folder_id") and note.get("folder_id") == folder_id)
                    or note.get("folder") == folder_name
                )
            ):
                count += 1
        item["note_count"] = count
        item["folder_id"] = item.get("folder_id") or item.get("id")
        item["folder"] = item.get("folder") or item.get("name")
        item["parent_id"] = (
            item.get("parent_id")
            or item.get("parent")
            or item.get("account_id")
            or f"acct-{str(item.get('account') or '').lower()}"
        )
        folders.append(item)
    return folders


def _export_payload(
    state: dict[str, Any], *, omit_attachment_bodies: bool = False
) -> dict[str, Any]:
    accounts = state.get("accounts") or []
    folders = _derive_folders(state)
    notes: list[dict[str, Any]] = []
    for raw in state.get("notes") or []:
        note = dict(raw)
        attachments = list(note.get("attachments") or [])
        note["attachments"] = attachments
        note["attachment_count"] = max(
            len(attachments), int(note.get("attachment_count") or 0)
        )
        note["has_attachments"] = bool(
            note.get("has_attachments")
            or attachments
            or note["attachment_count"]
            or "<img" in str(note.get("body_html") or "").lower()
        )
        if omit_attachment_bodies and note["has_attachments"]:
            # Mirror the real export path: attachment bodies are fetched
            # separately via get_notes_text without bulk base64 payloads.
            note["body_html"] = ""
        notes.append(note)
    recently_deleted = [
        {
            "account": folder["account"],
            "folder": folder["name"],
            "folder_id": folder.get("id", ""),
        }
        for folder in folders
        if folder.get("name") == "Recently Deleted"
    ]
    return {
        "available": True,
        "accounts": accounts,
        "folders": folders,
        "recently_deleted": recently_deleted,
        "notes": notes,
        "errors": list(state.get("errors") or []),
        "counts": {
            "accounts": len(accounts),
            "folders": len(folders),
            "notes": len(notes),
            "locked": sum(1 for n in notes if n.get("password_protected")),
            "attachments": sum(int(n.get("attachment_count") or 0) for n in notes),
        },
    }


def _find_note(state: dict[str, Any], note_id: str) -> dict[str, Any] | None:
    for note in state.get("notes") or []:
        if note.get("id") == note_id:
            return note
    return None


def _find_folder(
    state: dict[str, Any], account: str, folder: str, folder_id: str = ""
) -> dict[str, Any] | None:
    for item in state.get("folders") or []:
        if item.get("account") != account:
            continue
        if folder_id and (item.get("id") == folder_id or item.get("folder_id") == folder_id):
            return item
        if item.get("name") == folder or item.get("folder") == folder:
            return item
    return None


def _fake_text_from_html(raw_html: str) -> str:
    # Match the real MCP server exactly and keep table parsing consistent.
    return html_to_text(raw_html).strip()


def _run_tool(state: dict[str, Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "status":
        folders = _derive_folders(state)
        accounts = state.get("accounts") or []
        return {
            "available": True,
            "accounts": accounts,
            "folders": folders,
            "recently_deleted": [
                {
                    "account": f["account"],
                    "folder": f["name"],
                    "folder_id": f.get("id", ""),
                }
                for f in folders
                if f.get("name") == "Recently Deleted"
            ],
            "counts": {
                "accounts": len(accounts),
                "folders": len(folders),
                "notes": sum(int(f.get("note_count") or 0) for f in folders),
            },
        }
    if name == "export_notes":
        return _export_payload(state, omit_attachment_bodies=True)
    if name == "get_note":
        note_id = str(arguments.get("note_id") or "").strip()
        note = _find_note(state, note_id)
        if note is None:
            raise ValueError("Apple Note not found.")
        payload = _export_payload({**state, "notes": [note]})["notes"][0]
        return {"note": payload}
    if name == "get_note_raw":
        note_id = str(arguments.get("note_id") or "").strip()
        note = _find_note(state, note_id)
        if note is None:
            raise ValueError("Apple Note not found.")
        payload = _export_payload({**state, "notes": [note]})["notes"][0]
        # Fake bodies are already raw; real server raw tool preserves inline data.
        return {"note": payload}
    if name == "get_notes_text":
        raw_ids = arguments.get("note_ids")
        if not isinstance(raw_ids, list):
            raise ValueError("note_ids must be a list.")
        notes: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for raw_id in raw_ids:
            note_id = str(raw_id or "").strip()
            if not note_id or note_id in seen_ids:
                continue
            seen_ids.add(note_id)
            note = _find_note(state, note_id)
            if note is None:
                errors.append({"note_id": note_id, "error": "Apple Note not found."})
                continue
            if note.get("password_protected"):
                notes.append(
                    {
                        "id": note_id,
                        "found": True,
                        "password_protected": True,
                        "text": "",
                        "error": "",
                    }
                )
                continue
            raw_html = str(note.get("body_html") or "")
            extracted = _fake_text_from_html(raw_html)
            text = extracted or str(note.get("plaintext") or "").strip()
            notes.append(
                {
                    "id": note_id,
                    "found": True,
                    "password_protected": False,
                    "text": text,
                    "error": "",
                }
            )
        return {"notes": notes, "errors": errors}
    if name == "create_note":
        account = str(arguments.get("account") or "").strip()
        folder = str(arguments.get("folder") or "").strip()
        folder_id = str(arguments.get("folder_id") or "").strip()
        title = str(arguments.get("title") or "").strip()
        content = str(arguments.get("content") or "")
        if not account or not folder or not title:
            raise ValueError("account, folder, and title are required.")
        if not content.strip():
            raise ValueError("Note content cannot be empty.")
        target_folder = _find_folder(state, account, folder, folder_id)
        if target_folder is None:
            raise ValueError(f"Apple Notes folder not found: {folder}")
        next_id = int(state.get("next_note_id") or 1)
        state["next_note_id"] = next_id + 1
        note_id = f"x-coredata://fake/ICNote/p{next_id}"
        now = _iso_now()
        note = make_note(
            account,
            target_folder.get("name") or folder,
            title,
            note_id=note_id,
            body_html=_default_body_html(title, content),
            plaintext=f"{title}\n{content}".strip(),
            created=now,
            modified=now,
            account_id=target_folder.get("account_id", ""),
            folder_id=target_folder.get("id", ""),
        )
        state.setdefault("notes", []).append(note)
        return {
            "id": note_id,
            "account": account,
            "folder": target_folder.get("name") or folder,
            "title": title,
        }
    if name == "update_note":
        note_id = str(arguments.get("note_id") or "").strip()
        title = str(arguments.get("title") or "").strip()
        content = str(arguments.get("content") or "")
        if not note_id or not title:
            raise ValueError("note_id and title are required.")
        if not content.strip():
            raise ValueError("Note content cannot be empty.")
        note = _find_note(state, note_id)
        if note is None:
            raise RuntimeError("Apple Note not found.")
        if note.get("password_protected"):
            raise RuntimeError("Locked Apple Notes cannot be edited by automation.")
        if note.get("attachments") or int(note.get("attachment_count") or 0) > 0:
            raise RuntimeError(
                "Note has attachments; full-body edits are blocked to avoid "
                "stripping images or PDFs."
            )
        note["title"] = title
        note["body_html"] = _default_body_html(title, content)
        note["plaintext"] = f"{title}\n{content}".strip()
        note["modified"] = _iso_now()
        return {"id": note_id, "title": title}
    if name == "replace_note_html":
        note_id = str(arguments.get("note_id") or "").strip()
        html_body = str(arguments.get("html_body") or "")
        try:
            expected_count = int(arguments.get("expected_attachment_count"))
        except (TypeError, ValueError) as exc:
            raise ValueError("expected_attachment_count is required.") from exc
        if not note_id:
            raise ValueError("note_id is required.")
        if not html_body:
            raise ValueError("html_body is required.")
        note = _find_note(state, note_id)
        if note is None:
            raise RuntimeError("Apple Note not found.")
        if note.get("password_protected"):
            raise RuntimeError("Locked Apple Notes cannot be edited by automation.")
        live_count = len(note.get("attachments") or [])
        if live_count != expected_count:
            raise RuntimeError(
                "Apple Note attachment count changed before body replacement."
            )
        if state.get("fail_replace_note_html"):
            raise RuntimeError(str(state.get("fail_replace_note_html")))
        if state.get("corrupt_next_replace"):
            mode = str(state.get("corrupt_next_replace"))
            if mode == "drop_attachment":
                html_body = re.sub(
                    r"<(?:img|object|embed)\b[^>]*>",
                    "",
                    html_body,
                    flags=re.IGNORECASE,
                )
            elif mode == "rewrite_attachment":
                html_body = re.sub(
                    r"<(?:img|object|embed)\b[^>]*>",
                    '<img src="data:image/png;base64,CORRUPT">',
                    html_body,
                    flags=re.IGNORECASE,
                )
            elif mode == "text_mismatch":
                html_body = html_body + "<div>unexpected</div>"
            state["corrupt_next_replace"] = ""
        note["body_html"] = html_body
        plain = re.sub(r"<[^>]+>", " ", html_body)
        note["plaintext"] = " ".join(html.unescape(plain).split())
        note["modified"] = _iso_now()
        return {"id": note_id, "expected_attachment_count": expected_count}
    if name == "delete_note":
        note_id = str(arguments.get("note_id") or "").strip()
        if not note_id:
            raise ValueError("note_id is required.")
        note = _find_note(state, note_id)
        if note is None:
            raise RuntimeError("Apple Note not found.")
        current_folder = str(note.get("folder") or "")
        if current_folder in ("Recently Deleted", "Second Brain Trash"):
            raise RuntimeError(
                f"Note is already in {current_folder}; refusing to delete permanently."
            )
        account = str(note.get("account") or "")
        target = _find_folder(state, account, "Recently Deleted")
        destination = "Recently Deleted"
        if target is None:
            target = _find_folder(state, account, "Second Brain Trash")
            destination = "Second Brain Trash"
            if target is None:
                target = make_folder(
                    account,
                    "Second Brain Trash",
                    account_id=str(note.get("account_id") or ""),
                )
                state.setdefault("folders", []).append(target)
        note["folder"] = target.get("name") or destination
        note["folder_id"] = target.get("id", "")
        note["modified"] = _iso_now()
        return {"id": note_id, "destination": destination}
    raise ValueError(f"Unknown tool: {name}")


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _tool_result(name: str, payload: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
    if error is not None:
        return {
            "jsonrpc": "2.0",
            "id": None,
            "result": {
                "content": [{"type": "text", "text": error}],
                "isError": True,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": None,
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload or {}, ensure_ascii=False),
                }
            ],
            "isError": False,
        },
    }


def _handle_message(state_path: Path, message: dict[str, Any]) -> dict[str, Any] | None:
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
    if method != "tools/call":
        if request_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    state = read_state(state_path)
    name = str(params.get("name") or "")
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}

    state.setdefault("calls", []).append({"tool": name, "arguments": arguments})

    delay_tool = state.get("delay_tool")
    if delay_tool == name:
        delay_seconds = float(state.get("delay_seconds") or 0)
        delay_once = bool(state.get("delay_once"))
        if not delay_once or int(state.get("delay_remaining", 1)) > 0:
            if delay_once:
                state["delay_remaining"] = int(state.get("delay_remaining", 1)) - 1
            write_state(state_path, state)
            time.sleep(delay_seconds)

    if state.get("crash_tool") == name:
        remaining = int(state.get("crash_remaining", 1))
        if not state.get("crash_once") or remaining > 0:
            if state.get("crash_once"):
                state["crash_remaining"] = remaining - 1
            write_state(state_path, state)
            os._exit(1)

    if state.get("bad_export_payload") and name == "export_notes":
        write_state(state_path, state)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": "not valid json"}],
                "isError": False,
            },
        }

    if state.get("error_tool") == name:
        state.setdefault("failed_calls", []).append(name)
        write_state(state_path, state)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": str(state.get("error_message") or f"simulated {name} failure"),
                    }
                ],
                "isError": True,
            },
        }

    try:
        payload = _run_tool(state, name, arguments)
    except Exception as exc:  # noqa: BLE001 - report tool failures to client
        state.setdefault("failed_calls", []).append(name)
        write_state(state_path, state)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            },
        }

    write_state(state_path, state)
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True)
    args = parser.parse_args()
    state_path = Path(args.state)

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
        response = _handle_message(state_path, message)
        if response is not None:
            _send(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
