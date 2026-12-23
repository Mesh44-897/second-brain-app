import sqlite3
import subprocess
from pathlib import Path
import pytest

from backend.db import APP_ROOT, get_connection, init_db


def test_storage_directories_and_git_ignore() -> None:
    for folder_name in ("projects", "second-brain-data", "backup"):
        folder = APP_ROOT / folder_name
        assert not (folder / ".git").exists(), f"{folder} must not be a Git repo"

        result = subprocess.run(
            ["git", "check-ignore", "-q", f"{folder_name}/"],
            cwd=APP_ROOT,
            check=False,
        )
        assert result.returncode == 0, f"Git must ignore {folder_name}/"

        tracked = subprocess.run(
            ["git", "ls-files", "--", folder_name],
            cwd=APP_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        assert tracked.stdout.strip() == "", f"{folder_name}/ must not be tracked by Git"


def test_init_db_creates_expected_tables(tmp_path: Path) -> None:
    test_db = tmp_path / "test_second_brain.db"
    init_db(test_db)

    with get_connection(test_db) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;"
        ).fetchall()
        table_names = {row["name"] for row in rows}

    assert {
        "projects",
        "conversations",
        "messages",
        "approval_requests",
    }.issubset(table_names)


def test_foreign_key_enforcement(tmp_path: Path) -> None:
    test_db = tmp_path / "test_fk.db"
    init_db(test_db)

    with get_connection(test_db) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO messages (conversation_id, role, content, created_at)
                VALUES ('nonexistent-conv', 'user', 'Hello', '2026-12-11T16:40:00Z');
                """
            )
