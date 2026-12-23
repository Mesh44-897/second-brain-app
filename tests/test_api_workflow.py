from pathlib import Path
from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)


def test_end_to_end_auth_project_and_file_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))

    # 1. Unauthenticated project list must fail with 401
    assert client.get("/api/projects").status_code == 401

    # 2. Setup initial user
    assert client.get("/api/auth/status").json() == {"configured": False}
    setup_resp = client.post(
        "/api/auth/setup",
        json={"username": "test-user", "password": "strong-local-password"},
    )
    assert setup_resp.status_code == 200
    token = setup_resp.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 3. Create project via API
    create_resp = client.post(
        "/api/projects",
        json={
            "display_name": "LED lighting",
            "start_year": 2026,
            "description": "Kitchen strips",
            "starter_files": ["README.md"],
        },
        headers=headers,
    )
    assert create_resp.status_code == 200
    assert create_resp.json()["project"]["relative_path"] == "2026/led-lighting"

    # 4. Read and update README.md via API
    read_resp = client.get(
        "/api/projects/2026/led-lighting/file",
        params={"file_rel_path": "README.md"},
        headers=headers,
    )
    assert read_resp.status_code == 200
    sha = read_resp.json()["sha256"]

    write_resp = client.post(
        "/api/projects/2026/led-lighting/file",
        json={
            "file_rel_path": "README.md",
            "content": "# LED lighting\nUpdated notes.\n",
            "expected_sha256": sha,
        },
        headers=headers,
    )
    assert write_resp.status_code == 200

    # 5. Path traversal attempt via API must return 403
    bad_resp = client.get(
        "/api/projects/2026/led-lighting/file",
        params={"file_rel_path": "../../auth.json"},
        headers=headers,
    )
    assert bad_resp.status_code == 403

    # 6. Trash and restore via API
    trash_resp = client.post(
        "/api/projects/2026/led-lighting/trash",
        json={"file_rel_path": "README.md", "confirm_filename": "README.md"},
        headers=headers,
    )
    assert trash_resp.status_code == 200
    trash_id = trash_resp.json()["trashed"]["trash_id"]

    restore_resp = client.post(
        "/api/trash/restore",
        json={"trash_id": trash_id},
        headers=headers,
    )
    assert restore_resp.status_code == 200
