import hashlib
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.db import APP_ROOT
from backend.projects import (
    DEFAULT_PROJECTS_ROOT,
    SecurityPathError,
    atomic_write_text,
    resolve_safe_path,
)

DEFAULT_TRASH_ROOT = APP_ROOT / "second-brain-data" / "trash"

SUPPORTED_TEXT_EXTENSIONS = {
    ".md", ".txt", ".py", ".sql", ".json", ".toml", ".yaml", ".yml", ".csv"
}

class StaleFileError(RuntimeError):
    """Raised when a file on disk changed since it was loaded in the editor."""

def compute_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()

def list_project_files(
    project_rel_path: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> list[dict]:
    """List regular files inside a project folder (blocks traversal/symlinks)."""
    project_dir = resolve_safe_path(project_rel_path, root=projects_root)
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project folder not found: {project_rel_path}")

    items: list[dict] = []
    for entry in sorted(project_dir.rglob("*")):
        if entry.is_symlink():
            raise SecurityPathError(f"Symlink detected inside project: {entry.name}")
        if entry.is_file() and not entry.name.startswith("."):
            rel_to_project = entry.relative_to(project_dir).as_posix()
            ext = entry.suffix.lower()
            items.append(
                {
                    "relative_path": rel_to_project,
                    "size_bytes": entry.stat().st_size,
                    "editable_text": ext in SUPPORTED_TEXT_EXTENSIONS,
                }
            )
    return items

def read_project_file(
    project_rel_path: str,
    file_rel_path: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """Read a supported UTF-8 text file and return its content and SHA-256 hash."""
    target = resolve_safe_path(
        f"{project_rel_path}/{file_rel_path}",
        root=projects_root,
    )
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {file_rel_path}")
    if target.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
        raise ValueError(f"Unsupported file type for text preview/edit: {target.suffix}")

    content = target.read_text(encoding="utf-8")
    return {
        "project_rel_path": project_rel_path,
        "file_rel_path": file_rel_path,
        "content": content,
        "sha256": compute_sha256(content),
    }

def write_project_file(
    project_rel_path: str,
    file_rel_path: str,
    content: str,
    expected_sha256: str | None = None,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """
    Atomically write a supported text file.
    If `expected_sha256` is provided and differs from the file on disk,
    raises StaleFileError instead of silently overwriting.
    """
    target = resolve_safe_path(
        f"{project_rel_path}/{file_rel_path}",
        root=projects_root,
    )
    if target.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
        raise ValueError(f"Unsupported file type for writing: {target.suffix}")

    if target.exists():
        current_content = target.read_text(encoding="utf-8")
        current_hash = compute_sha256(current_content)
        if expected_sha256 is not None and current_hash != expected_sha256:
            raise StaleFileError(
                "File changed on disk since it was loaded; reload before saving."
            )

    atomic_write_text(target, content)
    return {
        "project_rel_path": project_rel_path,
        "file_rel_path": file_rel_path,
        "sha256": compute_sha256(content),
    }

def trash_project_file(
    project_rel_path: str,
    file_rel_path: str,
    confirm_filename: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    trash_root: Path = DEFAULT_TRASH_ROOT,
    extra_metadata: dict | None = None,
) -> dict:
    """
    Move a single file into application-managed trash after verifying
    the user typed the exact filename. Never permanently deletes files.
    """
    target = resolve_safe_path(
        f"{project_rel_path}/{file_rel_path}",
        root=projects_root,
    )
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {file_rel_path}")

    if confirm_filename.strip() != target.name:
        raise ValueError(
            f"Confirmation mismatch: expected '{target.name}', got '{confirm_filename}'."
        )

    trash_id = str(uuid.uuid4())
    item_dir = trash_root / trash_id
    item_dir.mkdir(parents=True, exist_ok=False)

    trashed_file = item_dir / target.name
    shutil.move(str(target), str(trashed_file))

    metadata = {
        "trash_id": trash_id,
        "project_rel_path": project_rel_path,
        "file_rel_path": file_rel_path,
        "filename": target.name,
        "trashed_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    atomic_write_text(item_dir / "metadata.json", json.dumps(metadata, indent=2))
    return metadata

def restore_trashed_file(
    trash_id: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    trash_root: Path = DEFAULT_TRASH_ROOT,
) -> dict:
    """Restore a previously trashed file back to its original project path."""
    item_dir = resolve_safe_path(trash_id, root=trash_root)
    meta_path = item_dir / "metadata.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"Trash item not found: {trash_id}")

    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    trashed_file = item_dir / metadata["filename"]
    destination = resolve_safe_path(
        f"{metadata['project_rel_path']}/{metadata['file_rel_path']}",
        root=projects_root,
    )
    if destination.exists():
        raise FileExistsError(
            f"Cannot restore; destination already exists: {metadata['file_rel_path']}"
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(trashed_file), str(destination))
    if metadata.get("attachment_metadata"):
        from backend.attachments import restore_attachment_metadata

        restore_attachment_metadata({**metadata, "_projects_root": projects_root})
    shutil.rmtree(item_dir)
    return metadata
