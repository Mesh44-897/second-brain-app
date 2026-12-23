import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from sqlite3 import IntegrityError

from backend.db import APP_ROOT, DEFAULT_DB_PATH, get_connection, init_db

DEFAULT_PROJECTS_ROOT = APP_ROOT / "projects"

ALLOWED_STARTER_FILES = {
    "README.md": "# {display_name}\n\n{description}\n",
    "measurements.md": "# {display_name} — Measurements\n\n",
    "decisions.md": "# {display_name} — Approved Decisions\n\n",
    "next-actions.md": "# {display_name} — Next Actions\n\n",
}


class SecurityPathError(ValueError):
    """Raised when a path escapes approved roots or uses a symlink."""


class ProjectConflictError(FileExistsError):
    """Raised when a target project folder or database record already exists."""

    def __init__(self, message: str, existing_files: list[str]) -> None:
        super().__init__(message)
        self.existing_files = existing_files


def slugify(display_name: str) -> str:
    """Convert a human project name like 'LED lighting' into 'led-lighting'."""
    cleaned = display_name.strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", cleaned)
    cleaned = cleaned.strip("-")
    if not cleaned:
        raise ValueError("Display name must contain at least one letter or number.")
    return cleaned


def resolve_safe_path(
    relative_path: str,
    root: Path = DEFAULT_PROJECTS_ROOT,
) -> Path:
    """
    Resolve a relative path inside `root` while blocking traversal ('..')
    and rejecting any symlink along the path.
    """
    if not relative_path or Path(relative_path).is_absolute():
        raise SecurityPathError("Path must be a non-empty relative path.")

    root_resolved = root.resolve()
    current = root_resolved

    for part in Path(relative_path).parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise SecurityPathError("Parent traversal ('..') is forbidden.")
        current = current / part
        if current.is_symlink():
            raise SecurityPathError(f"Symlinks are not allowed: {part}")

    final_resolved = current.resolve()
    if not final_resolved.is_relative_to(root_resolved):
        raise SecurityPathError("Resolved path escapes approved projects root.")

    return final_resolved


def atomic_write_text(target_path: Path, content: str) -> None:
    """Write UTF-8 text atomically using a temporary file in the same directory."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def create_project(
    display_name: str,
    start_year: int | None = None,
    description: str = "",
    is_private: bool = True,
    starter_files: list[str] | None = None,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Create a new project folder, starter files, and SQLite registry record."""
    init_db(db_path)

    year = start_year or datetime.now().year
    if year < 2000 or year > 2100:
        raise ValueError("start_year must be between 2000 and 2100.")

    slug = slugify(display_name)
    rel_project_path = f"{year}/{slug}"
    project_dir = resolve_safe_path(rel_project_path, root=projects_root)

    # Never overwrite or silently merge with an existing destination folder
    if project_dir.exists():
        existing = sorted(p.name for p in project_dir.iterdir())
        raise ProjectConflictError(
            f"Destination folder already exists: {rel_project_path}",
            existing_files=existing,
        )

    chosen_files = starter_files if starter_files is not None else ["README.md"]
    for filename in chosen_files:
        if filename not in ALLOWED_STARTER_FILES:
            raise ValueError(f"Unsupported starter file: {filename}")

    project_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_name = display_name.strip()
    clean_desc = description.strip()

    project_dir.mkdir(parents=True, exist_ok=False)

    created_files: list[str] = []
    for filename in chosen_files:
        file_path = resolve_safe_path(
            f"{rel_project_path}/{filename}",
            root=projects_root,
        )
        template = ALLOWED_STARTER_FILES[filename]
        rendered = template.format(
            display_name=clean_name,
            description=clean_desc or "Project notes.",
        )
        atomic_write_text(file_path, rendered)
        created_files.append(filename)

    try:
        with get_connection(db_path) as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    id, slug, display_name, start_year, relative_path,
                    description, is_private, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    slug,
                    clean_name,
                    year,
                    rel_project_path,
                    clean_desc,
                    1 if is_private else 0,
                    now_iso,
                ),
            )
    except IntegrityError as exc:
        raise ProjectConflictError(
            f"Project already registered in database: {rel_project_path}",
            existing_files=created_files,
        ) from exc

    return {
        "id": project_id,
        "slug": slug,
        "display_name": clean_name,
        "start_year": year,
        "relative_path": rel_project_path,
        "description": clean_desc,
        "is_private": is_private,
        "starter_files": created_files,
        "created_at": now_iso,
    }


def list_projects(db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Return all registered projects ordered by year descending, then name."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, slug, display_name, start_year, relative_path,
                   description, is_private, created_at
            FROM projects
            ORDER BY start_year DESC, display_name ASC
            """
        ).fetchall()

    return [
        {
            "id": row["id"],
            "slug": row["slug"],
            "display_name": row["display_name"],
            "start_year": row["start_year"],
            "relative_path": row["relative_path"],
            "description": row["description"],
            "is_private": bool(row["is_private"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _remove_project_from_db(
    project_id: str,
    project_rel_path: str,
    db_path: Path,
) -> dict:
    """Remove a project's registry row, search-index rows, and pending proposals."""
    from backend.keyword_index import init_fts

    init_fts(db_path)
    with get_connection(db_path) as conn:
        removed_chunks = conn.execute(
            """
            SELECT COUNT(*) FROM chunks_fts
            WHERE project_id = ? OR project_rel_path = ?
            """,
            (project_id, project_rel_path),
        ).fetchone()[0]
        removed_indexed_files = conn.execute(
            """
            SELECT COUNT(*) FROM indexed_files
            WHERE project_id = ? OR project_rel_path = ?
            """,
            (project_id, project_rel_path),
        ).fetchone()[0]

        pending_rows = conn.execute(
            """
            SELECT id, target_path FROM approval_requests
            WHERE action_type = 'file_write' AND status = 'pending'
            """
        ).fetchall()
        pending_ids: list[str] = []
        for pending_row in pending_rows:
            try:
                spec = json.loads(pending_row["target_path"])
            except (TypeError, json.JSONDecodeError):
                continue
            if (
                isinstance(spec, dict)
                and spec.get("project_rel_path") == project_rel_path
            ):
                pending_ids.append(pending_row["id"])

        conn.execute(
            """
            DELETE FROM chunks_fts
            WHERE project_id = ? OR project_rel_path = ?
            """,
            (project_id, project_rel_path),
        )
        conn.execute(
            """
            DELETE FROM indexed_files
            WHERE project_id = ? OR project_rel_path = ?
            """,
            (project_id, project_rel_path),
        )
        if pending_ids:
            conn.executemany(
                "DELETE FROM approval_requests WHERE id = ?",
                [(approval_id,) for approval_id in pending_ids],
            )
        cursor = conn.execute(
            "DELETE FROM projects WHERE id = ? AND relative_path = ?",
            (project_id, project_rel_path),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Project registry row changed during deletion: {project_rel_path}"
            )

    return {
        "removed_chunks": int(removed_chunks),
        "removed_indexed_files": int(removed_indexed_files),
        "removed_pending_proposals": len(pending_ids),
    }


def delete_project(
    project_rel_path: str,
    confirm_display_name: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
    trash_root: Path | None = None,
    qdrant_path: Path | None = None,
) -> dict:
    """
    Safely delete a registered project.

    Files are moved into application-managed trash with metadata.json; the
    registry row, FTS5 rows, Qdrant vectors, and pending file proposals are
    removed. Existing chat threads and backup snapshots are left untouched.
    """
    from backend.files import DEFAULT_TRASH_ROOT
    from backend.vector_index import DEFAULT_QDRANT_PATH, delete_project_vectors

    init_db(db_path)
    root_resolved = projects_root.resolve()
    project_dir = resolve_safe_path(project_rel_path, root=projects_root)
    normalized_rel = project_dir.relative_to(root_resolved).as_posix()

    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, slug, display_name, start_year, relative_path,
                   description, is_private, created_at
            FROM projects
            WHERE relative_path = ?
            """,
            (normalized_rel,),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(f"Project not found: {normalized_rel}")

    if (confirm_display_name or "").strip() != row["display_name"]:
        raise ValueError(
            "Confirmation mismatch: type the exact project display name "
            f"'{row['display_name']}'."
        )

    if trash_root is None:
        trash_root = DEFAULT_TRASH_ROOT
    if qdrant_path is None:
        qdrant_path = DEFAULT_QDRANT_PATH

    trash_id = str(uuid.uuid4())
    item_dir = trash_root / "projects" / trash_id
    now_iso = datetime.now(timezone.utc).isoformat()
    metadata = {
        "trash_type": "project",
        "trash_id": trash_id,
        "project_id": row["id"],
        "display_name": row["display_name"],
        "slug": row["slug"],
        "start_year": row["start_year"],
        "project_rel_path": normalized_rel,
        "description": row["description"],
        "is_private": bool(row["is_private"]),
        "registered_created_at": row["created_at"],
        "trashed_at": now_iso,
        "folder_moved": False,
        "trashed_folder": None,
    }

    item_dir_created = False
    trashed_folder: Path | None = None
    try:
        item_dir.mkdir(parents=True, exist_ok=False)
        item_dir_created = True
        if project_dir.exists():
            trashed_folder = item_dir / project_dir.name
            shutil.move(str(project_dir), str(trashed_folder))
            metadata["folder_moved"] = True
            metadata["trashed_folder"] = project_dir.name
        atomic_write_text(
            item_dir / "metadata.json",
            json.dumps(metadata, indent=2),
        )

        vector_stats = delete_project_vectors(
            project_id=row["id"],
            project_rel_path=normalized_rel,
            qdrant_path=qdrant_path,
        )
        db_stats = _remove_project_from_db(
            row["id"],
            normalized_rel,
            db_path,
        )
    except Exception:
        if item_dir_created:
            try:
                if trashed_folder is not None and trashed_folder.exists():
                    if not project_dir.exists():
                        project_dir.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(trashed_folder), str(project_dir))
                if item_dir.exists() and (
                    trashed_folder is None or not trashed_folder.exists()
                ):
                    shutil.rmtree(item_dir)
            except OSError:
                pass
        raise

    removed_year_folder = False
    year_dir = project_dir.parent
    if (
        year_dir.parent == root_resolved
        and year_dir.is_dir()
        and not year_dir.is_symlink()
    ):
        try:
            year_dir.rmdir()
            removed_year_folder = True
        except OSError:
            pass

    return {
        **metadata,
        "trash_dir": str(item_dir),
        **db_stats,
        **vector_stats,
        "removed_year_folder": removed_year_folder,
    }


def _build_parser() -> argparse.ArgumentParser:
    from backend.files import DEFAULT_TRASH_ROOT
    from backend.vector_index import DEFAULT_QDRANT_PATH

    parser = argparse.ArgumentParser(
        prog="python -m backend.projects",
        description="Manage local Second Brain projects.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    delete_parser = subparsers.add_parser(
        "delete",
        help="Move a project to recoverable trash and clean its indexes.",
    )
    delete_parser.add_argument("project_rel_path", help="e.g. 2026/bench")
    delete_parser.add_argument(
        "--confirm",
        dest="confirm_display_name",
        required=True,
        help="Exact project display name typed for confirmation.",
    )
    delete_parser.add_argument(
        "--projects-root",
        type=Path,
        default=DEFAULT_PROJECTS_ROOT,
    )
    delete_parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    delete_parser.add_argument("--trash-root", type=Path, default=DEFAULT_TRASH_ROOT)
    delete_parser.add_argument("--qdrant-path", type=Path, default=DEFAULT_QDRANT_PATH)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "delete":
        try:
            result = delete_project(
                args.project_rel_path,
                args.confirm_display_name,
                projects_root=args.projects_root,
                db_path=args.db_path,
                trash_root=args.trash_root,
                qdrant_path=args.qdrant_path,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
