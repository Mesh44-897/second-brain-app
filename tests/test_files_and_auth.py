from pathlib import Path
import pytest

from backend.auth import (
    configure_local_user,
    create_session_token,
    require_auth,
    revoke_session_token,
    verify_credentials,
)
from backend.files import (
    StaleFileError,
    list_project_files,
    read_project_file,
    restore_trashed_file,
    trash_project_file,
    write_project_file,
)
from backend.projects import create_project
from fastapi import HTTPException

def test_auth_configure_verify_and_session_lifecycle(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    configure_local_user("test-user", "correct-horse-battery", auth_file=auth_file)

    assert verify_credentials("test-user", "correct-horse-battery", auth_file=auth_file) is True
    assert verify_credentials("test-user", "wrong-password", auth_file=auth_file) is False

    # Missing header must raise 401
    with pytest.raises(HTTPException) as unauth_exc:
        require_auth(authorization=None)
    assert unauth_exc.value.status_code == 401

    token = create_session_token("test-user")
    assert require_auth(authorization=f"Bearer {token}") == "test-user"

    revoke_session_token(token)
    with pytest.raises(HTTPException):
        require_auth(authorization=f"Bearer {token}")

def test_read_write_stale_detection_and_recoverable_trash(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    trash_root = tmp_path / "trash"
    db_path = tmp_path / "test.db"

    create_project(
        display_name="Wooden Gate",
        start_year=2026,
        starter_files=["README.md", "measurements.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    # Read initial file and capture its SHA-256
    loaded = read_project_file("2026/wooden-gate", "measurements.md", projects_root=projects_root)
    original_hash = loaded["sha256"]

    # Valid save using matching expected_sha256 succeeds
    saved = write_project_file(
        "2026/wooden-gate",
        "measurements.md",
        "# Wooden Gate\n- Width: 1200mm\n",
        expected_sha256=original_hash,
        projects_root=projects_root,
    )
    assert saved["sha256"] != original_hash

    # Stale save using the old hash must fail with StaleFileError
    with pytest.raises(StaleFileError):
        write_project_file(
            "2026/wooden-gate",
            "measurements.md",
            "Overwriting blindly",
            expected_sha256=original_hash,
            projects_root=projects_root,
        )

    # Trash deletion requires exact typed filename
    with pytest.raises(ValueError):
        trash_project_file(
            "2026/wooden-gate",
            "measurements.md",
            confirm_filename="wrong.md",
            projects_root=projects_root,
            trash_root=trash_root,
        )

    trashed = trash_project_file(
        "2026/wooden-gate",
        "measurements.md",
        confirm_filename="measurements.md",
        projects_root=projects_root,
        trash_root=trash_root,
    )

    # Trashed file disappears from active project listing
    active_names = [f["relative_path"] for f in list_project_files("2026/wooden-gate", projects_root=projects_root)]
    assert "measurements.md" not in active_names

    # Restoring brings it right back
    restore_trashed_file(trashed["trash_id"], projects_root=projects_root, trash_root=trash_root)
    restored_names = [f["relative_path"] for f in list_project_files("2026/wooden-gate", projects_root=projects_root)]
    assert "measurements.md" in restored_names
