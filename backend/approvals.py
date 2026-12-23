import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.db import DEFAULT_DB_PATH, get_connection, init_db
from backend.files import SUPPORTED_TEXT_EXTENSIONS, compute_sha256
from backend.projects import (
    DEFAULT_PROJECTS_ROOT,
    atomic_write_text,
    resolve_safe_path,
)

PROPOSAL_PATTERN = re.compile(
    r"<<<PROPOSAL\s*(\{.*?\})\s*PROPOSAL>>>",
    re.DOTALL,
)

def _proposal_hash(project_rel_path: str, file_rel_path: str, content: str) -> str:
    raw = f"{project_rel_path}:{file_rel_path}:{content}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()

def extract_proposal_from_reply(reply_text: str) -> tuple[str, dict | None]:
    """Extract a structured <<<PROPOSAL {...} PROPOSAL>>> block from an AI reply."""
    match = PROPOSAL_PATTERN.search(reply_text)
    if not match:
        return reply_text.strip(), None

    cleaned_text = PROPOSAL_PATTERN.sub("", reply_text).strip()
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return cleaned_text, None

    if not isinstance(data, dict):
        return cleaned_text, None

    required = {"project_rel_path", "file_rel_path", "content"}
    if not required.issubset(data.keys()):
        return cleaned_text, None

    raw_content = (
        str(data["content"])
        .replace("\\r\\n", "\n")
        .replace("\\\\n", "\n")
        .replace("\\n", "\n")
    )

    return cleaned_text, {
        "project_rel_path": str(data["project_rel_path"]).strip(),
        "file_rel_path": str(data["file_rel_path"]).strip(),
        "content": raw_content,
        "mode": str(data.get("mode", "append")).strip().lower(),
    }

def create_file_proposal(
    project_rel_path: str,
    file_rel_path: str,
    content: str,
    mode: str = "append",
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Record a pending, SHA-256 bound file write proposal in SQLite."""
    init_db(db_path)
    if mode not in ("append", "replace"):
        raise ValueError("Proposal mode must be 'append' or 'replace'.")

    target = resolve_safe_path(
        f"{project_rel_path}/{file_rel_path}",
        root=projects_root,
    )
    if target.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
        raise ValueError(f"Unsupported target file type: {target.suffix}")

    base_sha256 = (
        compute_sha256(target.read_text(encoding="utf-8")) if target.is_file() else None
    )
    if mode == "append" and target.is_file():
        existing = target.read_text(encoding="utf-8").rstrip()
        final_content = (
            f"{existing}\n\n{content.strip()}\n" if existing else f"{content.strip()}\n"
        )
    else:
        final_content = f"{content.strip()}\n"

    approval_id = str(uuid.uuid4())
    target_rel = f"{project_rel_path}/{file_rel_path}"
    payload_hash = _proposal_hash(project_rel_path, file_rel_path, final_content)
    now_iso = datetime.now(timezone.utc).isoformat()

    stored_spec = json.dumps(
        {
            "project_rel_path": project_rel_path,
            "file_rel_path": file_rel_path,
            "mode": mode,
            "final_content": final_content,
            "base_sha256": base_sha256,
        }
    )

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO approval_requests (
                id, action_type, target_path, payload_sha256, status, created_at
            )
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (approval_id, "file_write", stored_spec, payload_hash, now_iso),
        )

    return {
        "id": approval_id,
        "action_type": "file_write",
        "project_rel_path": project_rel_path,
        "file_rel_path": file_rel_path,
        "target_display": f"projects/{target_rel}",
        "mode": mode,
        "final_content": final_content,
        "payload_sha256": payload_hash,
        "status": "pending",
        "created_at": now_iso,
    }

def list_pending_proposals(db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Return all pending file write proposals awaiting human review."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, action_type, target_path, payload_sha256, status, created_at
            FROM approval_requests
            WHERE status = 'pending' AND action_type = 'file_write'
            ORDER BY created_at DESC
            """
        ).fetchall()

    results: list[dict] = []
    for row in rows:
        spec = json.loads(row["target_path"])
        results.append(
            {
                "id": row["id"],
                "action_type": row["action_type"],
                "project_rel_path": spec["project_rel_path"],
                "file_rel_path": spec["file_rel_path"],
                "target_display": f"projects/{spec['project_rel_path']}/{spec['file_rel_path']}",
                "mode": spec["mode"],
                "final_content": spec["final_content"],
                "payload_sha256": row["payload_sha256"],
                "status": row["status"],
                "created_at": row["created_at"],
            }
        )
    return results

def decide_proposal(
    approval_id: str,
    approve: bool,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Approve (and execute once) or reject a pending proposal."""
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, action_type, target_path, payload_sha256, status
            FROM approval_requests
            WHERE id = ?
            """,
            (approval_id,),
        ).fetchone()

        if not row:
            raise FileNotFoundError(f"Approval request not found: {approval_id}")

        if row["status"] != "pending":
            raise RuntimeError(
                f"Proposal cannot be modified or replayed (current status: {row['status']})."
            )

        if not approve:
            conn.execute(
                """
                UPDATE approval_requests
                SET status = 'rejected', decided_at = ?
                WHERE id = ?
                """,
                (now_iso, approval_id),
            )
            return {"id": approval_id, "status": "rejected"}

        spec = json.loads(row["target_path"])
        expected_hash = _proposal_hash(
            spec["project_rel_path"],
            spec["file_rel_path"],
            spec["final_content"],
        )
        if expected_hash != row["payload_sha256"]:
            raise ValueError("Payload SHA-256 mismatch; refusing to execute.")

        target = resolve_safe_path(
            f"{spec['project_rel_path']}/{spec['file_rel_path']}",
            root=projects_root,
        )
        # Refuse to overwrite changes made after the proposal was prepared.
        if "base_sha256" in spec:
            base_sha256 = spec["base_sha256"]
            if base_sha256 is None:
                if target.exists():
                    raise RuntimeError(
                        "Target file was created after this proposal was prepared; "
                        "reject it or prepare a fresh proposal."
                    )
            else:
                if not target.is_file():
                    raise RuntimeError(
                        "Target file was removed or changed after this proposal was "
                        "prepared; reject it or prepare a fresh proposal."
                    )
                current_sha256 = compute_sha256(target.read_text(encoding="utf-8"))
                if current_sha256 != base_sha256:
                    raise RuntimeError(
                        "Target file changed on disk after this proposal was prepared; "
                        "reject it or prepare a fresh proposal."
                    )
        atomic_write_text(target, spec["final_content"])

        conn.execute(
            """
            UPDATE approval_requests
            SET status = 'executed', decided_at = ?, executed_at = ?
            WHERE id = ?
            """,
            (now_iso, now_iso, approval_id),
        )

    return {
        "id": approval_id,
        "status": "executed",
        "target_display": f"projects/{spec['project_rel_path']}/{spec['file_rel_path']}",
    }
