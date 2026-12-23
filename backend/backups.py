"""Local rolling snapshots and safe restore for the Second Brain.

Snapshots are written under ``backup/`` (mode 700). They contain:
- ``projects/``: the authoritative user notes
- ``second-brain-data/``: SQLite database (copied via SQLite's online backup
  API), trash, and the local Qdrant storage

Credentials (``auth.json``) are never included. SQLite WAL/SHM sidecar files
and lock files are skipped because the main database file is copied
consistently through SQLite itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from backend.db import APP_ROOT
from backend.projects import DEFAULT_PROJECTS_ROOT

DEFAULT_BACKUP_ROOT = APP_ROOT / "backup"
DEFAULT_DATA_DIR = APP_ROOT / "second-brain-data"
DEFAULT_KEEP = 7
SNAPSHOT_PREFIX = "snapshot-"
SNAPSHOT_NAME_RE = re.compile(r"^snapshot-(\d{8}T\d{12}Z)(?:-(\d+))?$")
SQLITE_MAGIC = b"SQLite format 3\x00"
SKIP_FILE_SUFFIXES = ("-wal", "-shm", "-journal")
SKIP_FILENAMES = {"auth.json", ".DS_Store", ".lock"}
MANIFEST_NAME = "manifest.json"


class BackupVerificationError(RuntimeError):
    """Raised when a snapshot fails integrity verification."""


def _chmod_private(path: Path, *, directory: bool = False) -> None:
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError:
        pass


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _copy_sqlite_file(source: Path, destination: Path) -> None:
    """Copy a live SQLite database consistently (including WAL contents)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_conn = sqlite3.connect(str(source), timeout=15.0)
    dest_conn = sqlite3.connect(str(destination))
    try:
        source_conn.backup(dest_conn)
        # Keep snapshot database files self-contained (no -wal/-shm sidecars
        # needed to read them later).
        dest_conn.commit()
        dest_conn.execute("PRAGMA journal_mode=DELETE;")
        dest_conn.commit()
    finally:
        dest_conn.close()
        source_conn.close()
    _chmod_private(destination)


def _copy_source_tree(
    source_root: Path,
    destination_root: Path,
    snapshot_root: Path,
    skip_roots: set[Path],
    files: list[dict],
) -> None:
    destination_root.mkdir(parents=True, exist_ok=True)
    _chmod_private(destination_root, directory=True)
    if not source_root.is_dir():
        return

    source_resolved = source_root.resolve()
    for dirpath, dirnames, filenames in os.walk(source_resolved, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            if child.is_symlink():
                continue
            resolved_child = child.resolve()
            if any(_is_within(resolved_child, skip) for skip in skip_roots):
                continue
            if name.startswith(".tmp-"):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        relative_dir = current.relative_to(source_resolved)
        target_dir = destination_root / relative_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        _chmod_private(target_dir, directory=True)

        for name in sorted(filenames):
            source_file = current / name
            if source_file.is_symlink() or not source_file.is_file():
                continue
            if name in SKIP_FILENAMES:
                continue
            if name.endswith(SKIP_FILE_SUFFIXES):
                continue
            if any(_is_within(source_file, skip) for skip in skip_roots):
                continue

            target_file = target_dir / name
            if _is_sqlite_file(source_file):
                _copy_sqlite_file(source_file, target_file)
            else:
                shutil.copyfile(source_file, target_file)
                _chmod_private(target_file)

            manifest_path = target_file.relative_to(snapshot_root).as_posix()
            files.append(
                {
                    "path": manifest_path,
                    "size_bytes": target_file.stat().st_size,
                    "sha256": _sha256_file(target_file),
                }
            )


def _snapshot_sort_key(snapshot_dir: Path) -> tuple[str, int]:
    match = SNAPSHOT_NAME_RE.match(snapshot_dir.name)
    if not match:
        return (snapshot_dir.name, 0)
    return (match.group(1), int(match.group(2) or 0))


def _existing_snapshot_dirs(backup_root: Path) -> list[Path]:
    if not backup_root.is_dir():
        return []
    return sorted(
        (
            entry
            for entry in backup_root.iterdir()
            if entry.is_dir() and SNAPSHOT_NAME_RE.match(entry.name)
        ),
        key=_snapshot_sort_key,
        reverse=True,
    )


def prune_backups(
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    keep: int = DEFAULT_KEEP,
) -> list[str]:
    """Keep only the newest ``keep`` snapshots, returning removed names."""
    if keep < 1:
        raise ValueError("keep must be at least 1.")
    snapshots = _existing_snapshot_dirs(Path(backup_root))
    removed: list[str] = []
    for old_snapshot in snapshots[keep:]:
        shutil.rmtree(old_snapshot)
        removed.append(old_snapshot.name)
    return removed


def create_backup(
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    data_dir: Path = DEFAULT_DATA_DIR,
    keep: int = DEFAULT_KEEP,
    now: datetime | None = None,
) -> dict:
    """Create a consistent snapshot and prune snapshots beyond ``keep``."""
    if keep < 1:
        raise ValueError("keep must be at least 1.")

    backup_root = Path(backup_root)
    projects_root = Path(projects_root)
    data_dir = Path(data_dir)

    backup_root.mkdir(parents=True, exist_ok=True)
    _chmod_private(backup_root, directory=True)

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    stamp = moment.strftime("%Y%m%dT%H%M%S%fZ")

    base_name = f"{SNAPSHOT_PREFIX}{stamp}"
    name = base_name
    suffix = 1
    while (backup_root / name).exists():
        name = f"{base_name}-{suffix}"
        suffix += 1

    temporary_dir = backup_root / f".tmp-{name}"
    if temporary_dir.exists():
        shutil.rmtree(temporary_dir)
    temporary_dir.mkdir(mode=0o700)
    _chmod_private(temporary_dir, directory=True)

    backup_resolved = backup_root.resolve()
    files: list[dict] = []
    created_at = moment.isoformat()
    try:
        # Copy projects first, then data. If data_dir happens to contain the
        # projects directory (e.g. an isolated test layout), skip it there so
        # it is not duplicated inside the snapshot.
        data_skip_roots = {projects_root.resolve(), backup_resolved}
        _copy_source_tree(
            source_root=projects_root,
            destination_root=temporary_dir / "projects",
            snapshot_root=temporary_dir,
            skip_roots={backup_resolved},
            files=files,
        )
        _copy_source_tree(
            source_root=data_dir,
            destination_root=temporary_dir / "second-brain-data",
            snapshot_root=temporary_dir,
            skip_roots=data_skip_roots,
            files=files,
        )

        files.sort(key=lambda item: item["path"])
        manifest = {
            "version": 1,
            "name": name,
            "created_at": created_at,
            "sources": {
                "projects": str(projects_root),
                "second_brain_data": str(data_dir),
            },
            "excluded": [
                "auth.json",
                "*-wal",
                "*-shm",
                "*-journal",
                ".lock",
                "backup root",
            ],
            "total_files": len(files),
            "total_bytes": sum(item["size_bytes"] for item in files),
            "files": files,
        }
        manifest_path = temporary_dir / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, indent=2) + "\n",
            encoding="utf-8",
        )
        _chmod_private(manifest_path)

        final_dir = backup_root / name
        temporary_dir.rename(final_dir)
    except Exception:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise

    pruned = prune_backups(backup_root=backup_root, keep=keep)
    return {
        "name": name,
        "path": str(final_dir),
        "created_at": created_at,
        "total_files": manifest["total_files"],
        "total_bytes": manifest["total_bytes"],
        "pruned": pruned,
    }


def _read_manifest(snapshot_dir: Path) -> dict:
    manifest_path = snapshot_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Snapshot manifest missing: {snapshot_dir.name}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Snapshot manifest is not a JSON object.")
    return data


def list_snapshots(backup_root: Path = DEFAULT_BACKUP_ROOT) -> list[dict]:
    """List snapshots newest first with manifest metadata when available."""
    snapshots: list[dict] = []
    for snapshot_dir in _existing_snapshot_dirs(Path(backup_root)):
        entry = {
            "name": snapshot_dir.name,
            "path": str(snapshot_dir),
            "created_at": None,
            "total_files": None,
            "total_bytes": None,
            "manifest_ok": False,
        }
        try:
            manifest = _read_manifest(snapshot_dir)
            entry.update(
                {
                    "created_at": manifest.get("created_at"),
                    "total_files": manifest.get("total_files"),
                    "total_bytes": manifest.get("total_bytes"),
                    "manifest_ok": True,
                }
            )
        except (OSError, ValueError):
            pass
        snapshots.append(entry)
    return snapshots


def resolve_snapshot(
    snapshot: str | Path,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
) -> Path:
    """Resolve a snapshot name (safe single path component) inside backup_root."""
    candidate = Path(snapshot)
    if candidate.is_absolute() or len(candidate.parts) != 1:
        raise ValueError("Snapshot must be a plain name inside the backup folder.")
    name = candidate.name
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        raise ValueError("Invalid snapshot name.")
    resolved = Path(backup_root) / name
    if not resolved.is_dir():
        raise FileNotFoundError(f"Backup snapshot not found: {name}")
    if not _is_within(resolved, Path(backup_root)):
        raise ValueError("Snapshot path escapes the backup folder.")
    return resolved


def verify_snapshot(
    snapshot: str | Path,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
) -> dict:
    """Verify manifest hashes, file sizes, and absence of forbidden files."""
    snapshot_dir = resolve_snapshot(snapshot, backup_root=backup_root)
    errors: list[str] = []
    try:
        manifest = _read_manifest(snapshot_dir)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "snapshot": snapshot_dir.name,
            "file_count": 0,
            "total_bytes": 0,
            "errors": [str(exc)],
        }

    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, list):
        return {
            "ok": False,
            "snapshot": snapshot_dir.name,
            "file_count": 0,
            "total_bytes": 0,
            "errors": ["Manifest files list is missing or invalid."],
        }

    expected_paths: set[str] = set()
    verified_bytes = 0
    for item in manifest_files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            errors.append("Manifest contains an invalid file entry.")
            continue
        relative_path = item["path"]
        expected_paths.add(relative_path)
        rel = Path(relative_path)
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or relative_path.startswith("/")
            or "\\" in relative_path
        ):
            errors.append(f"Unsafe path in manifest: {relative_path}")
            continue
        if rel.name == "auth.json":
            errors.append("Credentials file auth.json must not be in snapshots.")
            continue
        target = snapshot_dir / rel
        if not target.is_file() or target.is_symlink():
            errors.append(f"Missing file: {relative_path}")
            continue
        actual_size = target.stat().st_size
        if item.get("size_bytes") != actual_size:
            errors.append(
                f"Size mismatch for {relative_path}: "
                f"expected {item.get('size_bytes')}, found {actual_size}"
            )
        if item.get("sha256") != _sha256_file(target):
            errors.append(f"SHA-256 mismatch for {relative_path}")
        verified_bytes += actual_size

    actual_paths = {
        path.relative_to(snapshot_dir).as_posix()
        for path in snapshot_dir.rglob("*")
        if path.is_file() and path.name != MANIFEST_NAME
    }
    for extra in sorted(actual_paths - expected_paths):
        if Path(extra).name == "auth.json":
            errors.append("Credentials file auth.json must not be in snapshots.")
        else:
            errors.append(f"Unexpected file in snapshot: {extra}")

    return {
        "ok": not errors,
        "snapshot": snapshot_dir.name,
        "file_count": len(expected_paths),
        "total_bytes": verified_bytes,
        "errors": errors,
    }


def restore_backup(
    snapshot: str | Path,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    target_root: Path = APP_ROOT,
    force: bool = False,
) -> dict:
    """Restore a verified snapshot into ``target_root``.

    Refuses to overwrite existing data unless ``force=True``. With force, the
    previous ``projects/`` and ``second-brain-data/`` directories are moved into
    ``backup/pre-restore-.../`` for rollback, and any existing ``auth.json`` is
    preserved so the local login keeps working.
    """
    snapshot_dir = resolve_snapshot(snapshot, backup_root=backup_root)
    verification = verify_snapshot(snapshot_dir.name, backup_root=backup_root)
    if not verification["ok"]:
        raise BackupVerificationError(
            "Snapshot failed verification: " + "; ".join(verification["errors"])
        )

    target_root = Path(target_root)
    target_root.mkdir(parents=True, exist_ok=True)
    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)
    _chmod_private(backup_root, directory=True)

    target_projects = target_root / "projects"
    target_data = target_root / "second-brain-data"

    def has_content(path: Path) -> bool:
        if not path.exists():
            return False
        if path.is_dir():
            return any(path.iterdir())
        return True

    existing = [path for path in (target_projects, target_data) if has_content(path)]
    if existing and not force:
        raise FileExistsError(
            "Restore target already contains data; pass force=True (CLI --force) "
            "to replace it."
        )

    auth_bytes: bytes | None = None
    auth_path = target_data / "auth.json"
    if auth_path.is_file():
        auth_bytes = auth_path.read_bytes()

    displaced_path: str | None = None
    if existing and force:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        displaced_dir = backup_root / f"pre-restore-{stamp}"
        suffix = 1
        while displaced_dir.exists():
            displaced_dir = backup_root / f"pre-restore-{stamp}-{suffix}"
            suffix += 1
        displaced_dir.mkdir(mode=0o700)
        _chmod_private(displaced_dir, directory=True)
        for path in existing:
            shutil.move(str(path), str(displaced_dir / path.name))
        displaced_path = str(displaced_dir)

    for directory_name, destination in (
        ("projects", target_projects),
        ("second-brain-data", target_data),
    ):
        source = snapshot_dir / directory_name
        destination.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=False)
    _chmod_private(target_data, directory=True)
    _chmod_private(target_projects, directory=True)

    auth_preserved = False
    if auth_bytes is not None:
        auth_path.write_bytes(auth_bytes)
        _chmod_private(auth_path)
        auth_preserved = True

    return {
        "snapshot": snapshot_dir.name,
        "restored_into": str(target_root),
        "files_restored": verification["file_count"],
        "total_bytes": verification["total_bytes"],
        "auth_preserved": auth_preserved,
        "displaced_path": displaced_path,
        "reindex_recommended": True,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.backups",
        description="Create, verify, list, and restore local Second Brain backups.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="Create a snapshot now.")
    create_parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    create_parser.add_argument("--projects-root", type=Path, default=DEFAULT_PROJECTS_ROOT)
    create_parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    create_parser.add_argument("--keep", type=int, default=DEFAULT_KEEP)

    list_parser = subparsers.add_parser("list", help="List snapshots newest first.")
    list_parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)

    verify_parser = subparsers.add_parser("verify", help="Verify a snapshot.")
    verify_parser.add_argument("snapshot")
    verify_parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)

    restore_parser = subparsers.add_parser("restore", help="Restore a snapshot.")
    restore_parser.add_argument("snapshot")
    restore_parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    restore_parser.add_argument("--target-root", type=Path, default=APP_ROOT)
    restore_parser.add_argument("--force", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create_backup(
                backup_root=args.backup_root,
                projects_root=args.projects_root,
                data_dir=args.data_dir,
                keep=args.keep,
            )
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "list":
            snapshots = list_snapshots(backup_root=args.backup_root)
            print(json.dumps(snapshots, indent=2))
            return 0
        if args.command == "verify":
            result = verify_snapshot(args.snapshot, backup_root=args.backup_root)
            print(json.dumps(result, indent=2))
            return 0 if result["ok"] else 1
        if args.command == "restore":
            result = restore_backup(
                args.snapshot,
                backup_root=args.backup_root,
                target_root=args.target_root,
                force=args.force,
            )
            print(json.dumps(result, indent=2))
            return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
