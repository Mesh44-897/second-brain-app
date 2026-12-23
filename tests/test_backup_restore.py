from datetime import datetime, timedelta, timezone
import json
import sqlite3
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import configure_local_user
from backend.backups import (
    BackupVerificationError,
    create_backup,
    list_snapshots,
    main as backups_cli_main,
    restore_backup,
    verify_snapshot,
)
from backend.db import get_connection, init_db
from backend.main import app
from backend.projects import create_project


def _seed_app(tmp_path: Path) -> dict[str, Path]:
    projects_root = tmp_path / "projects"
    data_dir = tmp_path / "second-brain-data"
    backup_root = tmp_path / "backup"
    db_path = data_dir / "second_brain.db"
    auth_file = data_dir / "auth.json"

    configure_local_user("test-user", "strong-local-password", auth_file=auth_file)
    create_project(
        display_name="Garden Studio",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    project_readme = projects_root / "2026" / "garden-studio" / "README.md"
    project_readme.write_text(
        "# Garden Studio\n\nQuokkaBackupMarker and lavender paint.\n",
        encoding="utf-8",
    )

    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO conversations (id, project_id, title, created_at, updated_at) "
            "VALUES (?, NULL, ?, ?, ?)",
            (
                "conv-backup",
                "Backup thread",
                "2026-12-23T09:00:00+00:00",
                "2026-12-23T09:00:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            ("conv-backup", "Hello backup marker", "2026-12-23T09:00:00+00:00"),
        )

    trash_item = data_dir / "trash" / "item-1"
    trash_item.mkdir(parents=True)
    (trash_item / "metadata.json").write_text(
        json.dumps({"file": "old-note.md"}), encoding="utf-8"
    )

    return {
        "projects_root": projects_root,
        "data_dir": data_dir,
        "backup_root": backup_root,
        "db_path": db_path,
        "auth_file": auth_file,
        "project_readme": project_readme,
        "trash_item": trash_item,
    }


def _create(paths: dict[str, Path], now: datetime, keep: int = 7) -> dict:
    return create_backup(
        backup_root=paths["backup_root"],
        projects_root=paths["projects_root"],
        data_dir=paths["data_dir"],
        keep=keep,
        now=now,
    )


def test_create_backup_excludes_secrets_and_copies_wal_consistently(
    tmp_path: Path,
) -> None:
    paths = _seed_app(tmp_path)

    # Keep a WAL-only message uncheckpointed while the snapshot runs.
    live_conn = sqlite3.connect(str(paths["db_path"]))
    try:
        live_conn.execute("PRAGMA journal_mode=WAL;")
        live_conn.execute("PRAGMA wal_autocheckpoint=0;")
        live_conn.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at) "
            "VALUES ('conv-backup', 'assistant', ?, '2026-12-23T09:05:00+00:00')",
            ("Live WAL-only reply",),
        )
        live_conn.commit()
        wal_path = paths["db_path"].with_name("second_brain.db-wal")
        assert wal_path.is_file() and wal_path.stat().st_size > 0

        result = _create(
            paths,
            now=datetime(2026, 12, 23, 9, 0, 0, tzinfo=timezone.utc),
        )
    finally:
        live_conn.close()

    assert result["name"] == "snapshot-20261223T090000000000Z"
    snapshot_dir = paths["backup_root"] / result["name"]
    assert stat.S_IMODE(paths["backup_root"].stat().st_mode) == 0o700
    assert stat.S_IMODE(snapshot_dir.stat().st_mode) == 0o700
    assert (snapshot_dir / "projects" / "2026" / "garden-studio" / "README.md").is_file()
    assert (
        snapshot_dir
        / "second-brain-data"
        / "trash"
        / "item-1"
        / "metadata.json"
    ).is_file()

    snapshot_paths = [
        p.relative_to(snapshot_dir).as_posix()
        for p in snapshot_dir.rglob("*")
        if p.is_file()
    ]
    assert not any(Path(p).name == "auth.json" for p in snapshot_paths)
    assert not any(
        p.endswith(("-wal", "-shm", "-journal")) for p in snapshot_paths
    )
    assert not any(p.startswith("projects/../") for p in snapshot_paths)

    manifest = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"] == result["name"]
    assert manifest["total_files"] == len(manifest["files"])
    assert manifest["total_bytes"] == sum(item["size_bytes"] for item in manifest["files"])
    assert "auth.json" in manifest["excluded"]

    copied_db = snapshot_dir / "second-brain-data" / "second_brain.db"
    with sqlite3.connect(copied_db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        messages = [
            row[0]
            for row in conn.execute(
                "SELECT content FROM messages ORDER BY id"
            ).fetchall()
        ]
    assert "Hello backup marker" in messages
    assert "Live WAL-only reply" in messages

    verification = verify_snapshot(result["name"], backup_root=paths["backup_root"])
    assert verification["ok"] is True
    assert verification["file_count"] == manifest["total_files"]
    assert verification["errors"] == []


def test_restore_round_trip_refuses_overwrite_and_preserves_auth(
    tmp_path: Path,
) -> None:
    paths = _seed_app(tmp_path)
    now = datetime(2026, 12, 23, 10, 0, 0, tzinfo=timezone.utc)
    backup = _create(paths, now=now)
    snapshot_name = backup["name"]

    restored_root = tmp_path / "restored"
    result = restore_backup(
        snapshot_name,
        backup_root=paths["backup_root"],
        target_root=restored_root,
    )
    assert result["snapshot"] == snapshot_name
    assert result["files_restored"] == backup["total_files"]
    assert result["auth_preserved"] is False
    assert result["displaced_path"] is None
    assert result["reindex_recommended"] is True

    restored_readme = restored_root / "projects" / "2026" / "garden-studio" / "README.md"
    assert "QuokkaBackupMarker" in restored_readme.read_text(encoding="utf-8")
    assert (restored_root / "second-brain-data" / "second_brain.db").is_file()
    assert not (restored_root / "second-brain-data" / "auth.json").exists()
    with sqlite3.connect(restored_root / "second-brain-data" / "second_brain.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    assert not (restored_root / "second-brain-data" / "second_brain.db-wal").exists()

    # A second restore without force must refuse to overwrite existing data.
    (restored_root / "projects" / "scratch.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(FileExistsError):
        restore_backup(
            snapshot_name,
            backup_root=paths["backup_root"],
            target_root=restored_root,
            force=False,
        )

    # With force, the existing login is preserved and the old tree is displaced.
    preserved_auth = restored_root / "second-brain-data" / "auth.json"
    preserved_auth.write_text('{"username": "test-user", "keep": true}', encoding="utf-8")
    forced = restore_backup(
        snapshot_name,
        backup_root=paths["backup_root"],
        target_root=restored_root,
        force=True,
    )
    assert forced["auth_preserved"] is True
    assert forced["displaced_path"] is not None
    displaced = Path(forced["displaced_path"])
    assert displaced.is_relative_to(paths["backup_root"])
    assert (displaced / "projects" / "scratch.txt").read_text(encoding="utf-8") == "keep me"
    assert (restored_root / "projects" / "scratch.txt").exists() is False
    assert preserved_auth.read_text(encoding="utf-8") == '{"username": "test-user", "keep": true}'


def test_verify_detects_tampering_and_restore_refuses_corrupt_snapshot(
    tmp_path: Path,
) -> None:
    paths = _seed_app(tmp_path)
    backup = _create(
        paths, now=datetime(2026, 12, 23, 11, 0, 0, tzinfo=timezone.utc)
    )
    snapshot_dir = paths["backup_root"] / backup["name"]
    readme = snapshot_dir / "projects" / "2026" / "garden-studio" / "README.md"
    readme.write_text("# tampered\n", encoding="utf-8")

    verification = verify_snapshot(backup["name"], backup_root=paths["backup_root"])
    assert verification["ok"] is False
    assert any("README.md" in error for error in verification["errors"])

    with pytest.raises(BackupVerificationError):
        restore_backup(
            backup["name"],
            backup_root=paths["backup_root"],
            target_root=tmp_path / "restore-target",
        )

    with pytest.raises(ValueError):
        verify_snapshot("../escape", backup_root=paths["backup_root"])
    with pytest.raises(FileNotFoundError):
        verify_snapshot("snapshot-missing", backup_root=paths["backup_root"])


def test_rolling_retention_keeps_newest_snapshots(tmp_path: Path) -> None:
    paths = _seed_app(tmp_path)
    start = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    names: list[str] = []
    for index in range(8):
        result = _create(paths, now=start + timedelta(seconds=index), keep=7)
        names.append(result["name"])
        if index == 0:
            assert result["pruned"] == []
        if index == 7:
            assert result["pruned"] == [names[0]]

    listed = list_snapshots(paths["backup_root"])
    assert len(listed) == 7
    assert [item["name"] for item in listed] == sorted(names[1:], reverse=True)
    assert all(item["manifest_ok"] for item in listed)
    assert not (paths["backup_root"] / names[0]).exists()
    assert (paths["backup_root"] / names[-1]).exists()

    # A pre-restore safety directory is not treated as a rolling snapshot.
    safety = paths["backup_root"] / "pre-restore-keepme"
    safety.mkdir()
    assert [item["name"] for item in list_snapshots(paths["backup_root"])] == [
        item["name"] for item in listed
    ]
    assert safety.is_dir()


def test_backups_cli_create_list_and_verify(tmp_path: Path, capsys) -> None:
    paths = _seed_app(tmp_path)
    assert (
        backups_cli_main(
            [
                "create",
                "--backup-root",
                str(paths["backup_root"]),
                "--projects-root",
                str(paths["projects_root"]),
                "--data-dir",
                str(paths["data_dir"]),
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["name"].startswith("snapshot-")
    assert created["total_files"] >= 2

    assert backups_cli_main(["list", "--backup-root", str(paths["backup_root"])]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in listed] == [created["name"]]

    assert (
        backups_cli_main(
            [
                "verify",
                created["name"],
                "--backup-root",
                str(paths["backup_root"]),
            ]
        )
        == 0
    )
    verified = json.loads(capsys.readouterr().out)
    assert verified["ok"] is True


def test_backup_api_requires_auth_and_round_trips_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    projects_root = tmp_path / "projects"
    data_dir = tmp_path / "second-brain-data"
    backup_root = tmp_path / "backup"
    monkeypatch.setenv("SB_AUTH_FILE", str(data_dir / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(data_dir / "second_brain.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(projects_root))
    monkeypatch.setenv("SB_TRASH_ROOT", str(data_dir / "trash"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(data_dir / "qdrant_storage"))
    monkeypatch.setenv("SB_BACKUP_ROOT", str(backup_root))

    with TestClient(app) as client:
        assert client.get("/api/backups").status_code == 401
        assert client.post("/api/backups").status_code == 401

        setup = client.post(
            "/api/auth/setup",
            json={"username": "test-user", "password": "strong-local-password"},
        )
        assert setup.status_code == 200
        headers = {"Authorization": f"Bearer {setup.json()['token']}"}

        project = client.post(
            "/api/projects",
            json={
                "display_name": "Garden Studio",
                "start_year": 2026,
                "starter_files": ["README.md"],
            },
            headers=headers,
        )
        assert project.status_code == 200

        created = client.post("/api/backups", headers=headers)
        assert created.status_code == 200
        backup = created.json()["backup"]
        assert backup["total_files"] >= 2
        snapshot_dir = backup_root / backup["name"]
        assert (snapshot_dir / "projects" / "2026" / "garden-studio" / "README.md").is_file()
        assert not any(p.name == "auth.json" for p in snapshot_dir.rglob("*"))

        listed = client.get("/api/backups", headers=headers)
        assert listed.status_code == 200
        assert listed.json()["retention_limit"] == 7
        assert [item["name"] for item in listed.json()["backups"]] == [backup["name"]]

        verified = client.post(
            f"/api/backups/{backup['name']}/verify", headers=headers
        )
        assert verified.status_code == 200
        assert verified.json()["ok"] is True

        missing = client.post("/api/backups/snapshot-missing/verify", headers=headers)
        assert missing.status_code == 404
