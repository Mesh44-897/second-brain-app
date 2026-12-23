import os
import re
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
