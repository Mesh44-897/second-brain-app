import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from backend import main
from backend import projects as projects_module
from backend.approvals import create_file_proposal, list_pending_proposals
from backend.chat_store import (
    add_message,
    create_conversation,
    get_conversation_messages,
    list_conversations,
)
from backend.db import get_connection
from backend.hybrid_search import hybrid_retrieve, sync_all_indexes
from backend.keyword_index import search_keyword_chunks
from backend.projects import (
    SecurityPathError,
    create_project,
    delete_project,
    list_projects,
)
from backend.vector_index import (
    COLLECTION_NAME,
    search_vector_chunks,
    sync_vector_index,
)
from tests.test_vector_index import _toy_semantic_embed

ROOT = Path(__file__).resolve().parents[1]


def _paths(tmp_path: Path) -> dict[str, Path]:
    return {
        "projects_root": tmp_path / "projects",
        "db_path": tmp_path / "app.db",
        "trash_root": tmp_path / "trash",
        "qdrant_path": tmp_path / "qdrant",
    }


def _create(paths: dict[str, Path], name: str, year: int = 2026, **kwargs) -> dict:
    return create_project(
        display_name=name,
        start_year=year,
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        **kwargs,
    )


def test_delete_project_moves_to_trash_cleans_data_and_keeps_chat(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    bench = _create(paths, "Bench", starter_files=["README.md", "decisions.md"])
    garden = _create(paths, "Garden Studio", starter_files=["README.md"])

    bench_dir = paths["projects_root"] / "2026" / "bench"
    garden_dir = paths["projects_root"] / "2026" / "garden-studio"
    bench_notes = "# Bench\n\nBenchUniqueMarker workbench notes.\n"
    (bench_dir / "decisions.md").write_text(bench_notes, encoding="utf-8")

    sync_all_indexes(
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )

    bench_proposal = create_file_proposal(
        "2026/bench",
        "decisions.md",
        "- Pending bench update.",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
    )
    garden_proposal = create_file_proposal(
        "2026/garden-studio",
        "README.md",
        "- Pending garden update.",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
    )
    conversation = create_conversation(
        title="Bench thread",
        project_id=bench["id"],
        db_path=paths["db_path"],
    )
    add_message(
        conversation["id"],
        "user",
        "BenchUniqueMarker question",
        db_path=paths["db_path"],
    )
    add_message(
        conversation["id"],
        "assistant",
        "Answer kept after deletion.",
        db_path=paths["db_path"],
    )

    result = delete_project(
        "2026/bench",
        "Bench",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        trash_root=paths["trash_root"],
        qdrant_path=paths["qdrant_path"],
    )

    assert result["display_name"] == "Bench"
    assert result["folder_moved"] is True
    assert result["trashed_folder"] == "bench"
    assert result["removed_year_folder"] is False
    assert result["removed_pending_proposals"] == 1
    assert result["removed_indexed_files"] == 2
    assert result["removed_chunks"] > 0
    assert result["deleted_points"] > 0

    # The project folder moved intact (including edits) into recoverable trash.
    assert not bench_dir.exists()
    trash_item = paths["trash_root"] / "projects" / result["trash_id"]
    assert Path(result["trash_dir"]) == trash_item
    assert (trash_item / "bench" / "decisions.md").read_text(encoding="utf-8") == bench_notes
    metadata = json.loads((trash_item / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["trash_type"] == "project"
    assert metadata["project_id"] == bench["id"]
    assert metadata["project_rel_path"] == "2026/bench"
    assert metadata["display_name"] == "Bench"
    assert metadata["folder_moved"] is True
    assert metadata["trashed_folder"] == "bench"

    # Only the other project remains, with its files untouched.
    remaining = list_projects(db_path=paths["db_path"])
    assert [project["id"] for project in remaining] == [garden["id"]]
    assert (garden_dir / "README.md").is_file()
    assert (paths["projects_root"] / "2026").is_dir()

    with get_connection(paths["db_path"]) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM projects WHERE id = ?", (bench["id"],)
        ).fetchone()[0] == 0
        assert conn.execute(
            """
            SELECT COUNT(*) FROM chunks_fts
            WHERE project_id = ? OR project_rel_path = ?
            """,
            (bench["id"], "2026/bench"),
        ).fetchone()[0] == 0
        assert conn.execute(
            """
            SELECT COUNT(*) FROM indexed_files
            WHERE project_id = ? OR project_rel_path = ?
            """,
            (bench["id"], "2026/bench"),
        ).fetchone()[0] == 0
        conv_row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?", (conversation["id"],)
        ).fetchone()
        assert conv_row is not None
        assert conv_row["project_id"] is None
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
            (conversation["id"],),
        ).fetchone()[0] == 2

    assert [item["id"] for item in list_pending_proposals(db_path=paths["db_path"])] == [
        garden_proposal["id"]
    ]
    assert bench_proposal["id"] not in {
        item["id"] for item in list_pending_proposals(db_path=paths["db_path"])
    }
    assert [conv["id"] for conv in list_conversations(db_path=paths["db_path"])] == [
        conversation["id"]
    ]
    assert len(
        get_conversation_messages(conversation["id"], db_path=paths["db_path"])
    ) == 2

    # Neither keyword nor vector retrieval returns the deleted project.
    assert search_keyword_chunks("BenchUniqueMarker", db_path=paths["db_path"]) == []
    vector_hits = search_vector_chunks(
        "BenchUniqueMarker",
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )
    assert all(hit["project_id"] != bench["id"] for hit in vector_hits)
    hybrid_hits = hybrid_retrieve(
        "BenchUniqueMarker",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )
    assert all(hit["project_id"] != bench["id"] for hit in hybrid_hits)


def test_delete_last_project_removes_empty_year_and_vector_collection(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    _create(paths, "Solo Project", year=2025, starter_files=["README.md"])
    sync_all_indexes(
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )
    # Seed an extra vector point so the direct removal is exercised.
    sync_vector_index(
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )

    result = delete_project(
        "2025/solo-project",
        "Solo Project",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        trash_root=paths["trash_root"],
        qdrant_path=paths["qdrant_path"],
    )

    assert result["folder_moved"] is True
    assert result["removed_year_folder"] is True
    assert not (paths["projects_root"] / "2025").exists()
    assert paths["projects_root"].is_dir()
    assert list_projects(db_path=paths["db_path"]) == []
    assert search_keyword_chunks("Solo", db_path=paths["db_path"]) == []
    assert (
        search_vector_chunks(
            "Solo",
            qdrant_path=paths["qdrant_path"],
            embed_fn=_toy_semantic_embed,
        )
        == []
    )

    # Syncing an empty project registry must not leave an orphaned collection.
    stats = sync_vector_index(
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )
    assert stats["indexed_chunks"] == 0
    client = QdrantClient(path=str(paths["qdrant_path"]))
    try:
        names = {collection.name for collection in client.get_collections().collections}
    finally:
        client.close()
    assert COLLECTION_NAME not in names


def test_delete_project_rejects_bad_confirmation_missing_and_traversal(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    _create(paths, "Bench")
    bench_dir = paths["projects_root"] / "2026" / "bench"
    readme = bench_dir / "README.md"
    original = readme.read_text(encoding="utf-8")

    for wrong in ("bench", "Bench Extra", "", "Ben"):
        with pytest.raises(ValueError, match="Confirmation mismatch"):
            delete_project(
                "2026/bench",
                wrong,
                projects_root=paths["projects_root"],
                db_path=paths["db_path"],
                trash_root=paths["trash_root"],
                qdrant_path=paths["qdrant_path"],
            )
        assert readme.read_text(encoding="utf-8") == original
        assert len(list_projects(db_path=paths["db_path"])) == 1

    with pytest.raises(FileNotFoundError, match="Project not found"):
        delete_project(
            "2026/missing",
            "Missing",
            projects_root=paths["projects_root"],
            db_path=paths["db_path"],
            trash_root=paths["trash_root"],
            qdrant_path=paths["qdrant_path"],
        )

    with pytest.raises(SecurityPathError):
        delete_project(
            "../escape",
            "Escape",
            projects_root=paths["projects_root"],
            db_path=paths["db_path"],
            trash_root=paths["trash_root"],
            qdrant_path=paths["qdrant_path"],
        )

    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("do not move", encoding="utf-8")
    (paths["projects_root"] / "2026" / "linked").symlink_to(
        outside, target_is_directory=True
    )
    with pytest.raises(SecurityPathError):
        delete_project(
            "2026/linked",
            "linked",
            projects_root=paths["projects_root"],
            db_path=paths["db_path"],
            trash_root=paths["trash_root"],
            qdrant_path=paths["qdrant_path"],
        )
    assert marker.read_text(encoding="utf-8") == "do not move"
    assert not (paths["trash_root"] / "projects").exists()


def test_delete_project_handles_missing_folder(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    ghost = _create(paths, "Ghost")
    ghost_dir = paths["projects_root"] / "2026" / "ghost"
    proposal = create_file_proposal(
        "2026/ghost",
        "README.md",
        "- Pending ghost update.",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
    )
    sync_all_indexes(
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )
    shutil.rmtree(ghost_dir)

    result = delete_project(
        "2026/ghost",
        "Ghost",
        projects_root=paths["projects_root"],
        db_path=paths["db_path"],
        trash_root=paths["trash_root"],
        qdrant_path=paths["qdrant_path"],
    )

    assert result["project_id"] == ghost["id"]
    assert result["folder_moved"] is False
    assert result["trashed_folder"] is None
    assert result["removed_year_folder"] is True
    assert result["removed_pending_proposals"] == 1
    assert proposal["id"] not in {
        item["id"] for item in list_pending_proposals(db_path=paths["db_path"])
    }
    trash_item = paths["trash_root"] / "projects" / result["trash_id"]
    metadata = json.loads((trash_item / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["folder_moved"] is False
    assert metadata["trashed_folder"] is None
    assert not ghost_dir.exists()
    assert list_projects(db_path=paths["db_path"]) == []
    assert search_keyword_chunks("Ghost", db_path=paths["db_path"]) == []
    vector_hits = search_vector_chunks(
        "Ghost",
        qdrant_path=paths["qdrant_path"],
        embed_fn=_toy_semantic_embed,
    )
    assert all(hit["project_id"] != ghost["id"] for hit in vector_hits)


def test_delete_project_restores_folder_when_db_cleanup_fails(
    tmp_path: Path, monkeypatch
) -> None:
    paths = _paths(tmp_path)
    _create(paths, "Bench")
    bench_dir = paths["projects_root"] / "2026" / "bench"
    readme = bench_dir / "README.md"
    original = readme.read_text(encoding="utf-8")

    def failing_db_cleanup(*_args, **_kwargs):
        raise RuntimeError("simulated database cleanup failure")

    monkeypatch.setattr(
        projects_module, "_remove_project_from_db", failing_db_cleanup
    )
    with pytest.raises(RuntimeError, match="simulated database cleanup failure"):
        delete_project(
            "2026/bench",
            "Bench",
            projects_root=paths["projects_root"],
            db_path=paths["db_path"],
            trash_root=paths["trash_root"],
            qdrant_path=paths["qdrant_path"],
        )

    assert readme.read_text(encoding="utf-8") == original
    assert len(list_projects(db_path=paths["db_path"])) == 1
    trash_projects = paths["trash_root"] / "projects"
    assert not trash_projects.exists() or list(trash_projects.iterdir()) == []


def test_delete_project_cli(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _create(paths, "Bench")
    _create(paths, "Keep Me")
    base_command = [
        sys.executable,
        "-m",
        "backend.projects",
        "delete",
        "2026/bench",
        "--projects-root",
        str(paths["projects_root"]),
        "--db-path",
        str(paths["db_path"]),
        "--trash-root",
        str(paths["trash_root"]),
        "--qdrant-path",
        str(paths["qdrant_path"]),
    ]

    wrong = subprocess.run(
        [*base_command, "--confirm", "bench"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert wrong.returncode == 2
    error_payload = json.loads(wrong.stderr)
    assert "Confirmation mismatch" in error_payload["error"]
    assert (paths["projects_root"] / "2026" / "bench").is_dir()
    assert len(list_projects(db_path=paths["db_path"])) == 2

    deleted = subprocess.run(
        [*base_command, "--confirm", "Bench"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert deleted.returncode == 0, deleted.stderr
    payload = json.loads(deleted.stdout)
    assert payload["display_name"] == "Bench"
    assert payload["folder_moved"] is True
    assert not (paths["projects_root"] / "2026" / "bench").exists()
    assert (
        paths["trash_root"]
        / "projects"
        / payload["trash_id"]
        / "bench"
        / "README.md"
    ).is_file()
    assert [project["display_name"] for project in list_projects(db_path=paths["db_path"])] == [
        "Keep Me"
    ]


def test_delete_project_api_requires_auth_confirmation_and_lifecycle(
    tmp_path: Path, monkeypatch
) -> None:
    paths = _paths(tmp_path)
    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(paths["db_path"]))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(paths["projects_root"]))
    monkeypatch.setenv("SB_TRASH_ROOT", str(paths["trash_root"]))
    monkeypatch.setenv("SB_QDRANT_PATH", str(paths["qdrant_path"]))

    with TestClient(main.app) as client:
        assert client.request(
            "DELETE",
            "/api/projects/2026/bench",
            json={"confirm_display_name": "Bench"},
        ).status_code == 401

        setup = client.post(
            "/api/auth/setup",
            json={"username": "test-user", "password": "strong-local-password"},
        )
        headers = {"Authorization": f"Bearer {setup.json()['token']}"}
        created = client.post(
            "/api/projects",
            json={
                "display_name": "Bench",
                "start_year": 2026,
                "starter_files": ["README.md"],
            },
            headers=headers,
        )
        assert created.status_code == 200

        wrong = client.request(
            "DELETE",
            "/api/projects/2026/bench",
            json={"confirm_display_name": "bench"},
            headers=headers,
        )
        assert wrong.status_code == 400
        assert "Confirmation mismatch" in wrong.json()["detail"]
        assert (paths["projects_root"] / "2026" / "bench").is_dir()

        missing = client.request(
            "DELETE",
            "/api/projects/2026/missing",
            json={"confirm_display_name": "Missing"},
            headers=headers,
        )
        assert missing.status_code == 404

        deleted = client.request(
            "DELETE",
            "/api/projects/2026/bench",
            json={"confirm_display_name": "Bench"},
            headers=headers,
        )
        assert deleted.status_code == 200
        meta = deleted.json()["deleted"]
        assert meta["display_name"] == "Bench"
        assert meta["folder_moved"] is True
        assert (Path(meta["trash_dir"]) / "bench" / "README.md").is_file()

        assert client.get("/api/projects", headers=headers).json() == {"projects": []}
        assert (
            client.get("/api/projects/2026/bench/files", headers=headers).status_code
            == 404
        )
