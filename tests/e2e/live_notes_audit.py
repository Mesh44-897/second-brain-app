"""Opt-in live read-only audit of the real Apple Notes MCP server.

This script is intentionally not named ``test_*`` so regular pytest runs stay
offline and never touch real Apple Notes. Run it manually only after taking and
verifying a Notes backup:

    .venv/bin/python tests/e2e/live_notes_audit.py --yes
    .venv/bin/python tests/e2e/live_notes_audit.py --yes --export

It is strictly read-only: it calls ``status``, ``tools/list``, and (with
``--export``) ``export_notes``. It never calls create/update/delete tools and
never prints note titles, bodies, or attachment URLs. Export checks only
aggregate counts, error records, and that locked notes have empty bodies and
inline base64 data URLs are stripped.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.notes_mcp import (  # noqa: E402
    NotesMCPError,
    get_notes_client,
    notes_export,
    notes_status,
    reset_notes_client,
)


def _account_and_folder_summary(status: dict) -> dict:
    accounts = status.get("accounts") or []
    folders = status.get("folders") or []
    return {
        "accounts": [
            {"name": str(item.get("name", "")), "id": str(item.get("id", ""))}
            for item in accounts
        ],
        "folder_count": len(folders),
        "folder_names": sorted(
            {str(item.get("name", "")) for item in folders if item.get("name")}
        ),
        "recently_deleted": [
            {
                "account": str(item.get("account", "")),
                "folder": str(item.get("folder", "")),
            }
            for item in (status.get("recently_deleted") or [])
        ],
        "counts": status.get("counts") or {},
    }


def _export_audit(payload: dict) -> dict:
    notes = payload.get("notes") if isinstance(payload.get("notes"), list) else []
    locked = [note for note in notes if note.get("password_protected")]
    locked_with_body = [
        str(note.get("id", ""))
        for note in locked
        if (note.get("body_html") or "").strip() or (note.get("plaintext") or "").strip()
    ]
    inline_data_url_pattern = re.compile(
        r"data:[^\"']*;base64,[A-Za-z0-9+/=]{8,}", re.IGNORECASE
    )
    inline_data_url_notes = [
        str(note.get("id", ""))
        for note in notes
        if inline_data_url_pattern.search(str(note.get("body_html") or ""))
    ]
    return {
        "counts": payload.get("counts") or {},
        "errors_count": len(payload.get("errors") or []),
        "errors": [
            {
                "note_id": str(item.get("note_id", "")),
                "error": str(item.get("error", ""))[:200],
            }
            for item in (payload.get("errors") or [])[:20]
            if isinstance(item, dict)
        ],
        "locked_notes": len(locked),
        "locked_notes_with_body": len(locked_with_body),
        "attachment_notes": sum(1 for note in notes if note.get("has_attachments")),
        "inline_base64_notes": len(inline_data_url_notes),
        "notes_checked": len(notes),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm that a verified backup exists and a read-only audit is intended.",
    )
    parser.add_argument(
        "--export",
        action="store_true",
        help="Also run the full read-only export (can take several minutes).",
    )
    args = parser.parse_args(argv)
    if not args.yes and os.environ.get("SB_LIVE_NOTES_AUDIT") != "1":
        print(
            "Refusing to touch real Apple Notes without --yes "
            "(or SB_LIVE_NOTES_AUDIT=1). Take a backup first.",
            file=sys.stderr,
        )
        return 2

    result: dict = {"mode": "read_only"}
    try:
        client = get_notes_client()
        tools = client.list_tools()
        result["tools"] = sorted(str(tool.get("name", "")) for tool in tools)
        status = notes_status(client=client)
        result["status"] = _account_and_folder_summary(status)
        if args.export:
            exported = notes_export(client=client)
            result["export"] = _export_audit(exported)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except NotesMCPError as exc:
        print(f"Apple Notes read-only audit failed: {exc}", file=sys.stderr)
        return 1
    finally:
        reset_notes_client()


if __name__ == "__main__":
    raise SystemExit(main())
