from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from backend.auth import create_session_token, revoke_session_token
from backend.brain_dumps import create_brain_dump, list_brain_dumps
from backend.files import list_project_files
from backend.hybrid_search import hybrid_retrieve, sync_all_indexes
from backend.keyword_index import search_keyword_chunks
from backend.main import app
from backend.projects import SecurityPathError, create_project
from tests.test_vector_index import _toy_semantic_embed


def _make_project(tmp_path: Path, name: str = "Garden Studio") -> tuple[Path, Path]:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "app.db"
    create_project(
        display_name=name,
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    return projects_root, db_path


def test_create_list_and_file_listing_round_trip(tmp_path: Path) -> None:
    projects_root, _ = _make_project(tmp_path)

    first = create_brain_dump(
        "2026/garden-studio",
        title="Shed ideas",
        content="First paragraph about insulation.\n\nSecond paragraph about shelves.",
        projects_root=projects_root,
    )
    assert first["file_rel_path"].startswith("brain-dumps/")
    assert first["file_rel_path"].endswith("-shed-ideas.md")
    assert first["title"] == "Shed ideas"
    assert first["excerpt"] == "First paragraph about insulation. Second paragraph about shelves."

    # Two untitled dumps in the same second must not overwrite each other.
    second = create_brain_dump(
        "2026/garden-studio",
        content="An untitled quick thought.",
        title=None,
        projects_root=projects_root,
    )
    third = create_brain_dump(
        "2026/garden-studio",
        content="Another untitled quick thought.",
        title="   ",
        projects_root=projects_root,
    )
    assert len({first["file_rel_path"], second["file_rel_path"], third["file_rel_path"]}) == 3

    disk_path = projects_root / "2026/garden-studio" / first["file_rel_path"]
    text = disk_path.read_text(encoding="utf-8")
    assert "type: brain_dump" in text
    assert "# Shed ideas" in text
    assert "Second paragraph about shelves." in text

    listed = list_brain_dumps("2026/garden-studio", projects_root=projects_root)
    assert len(listed) == 3
    assert {item["file_rel_path"] for item in listed} == {
        first["file_rel_path"],
        second["file_rel_path"],
        third["file_rel_path"],
    }
    assert listed[0]["created_at"] >= listed[-1]["created_at"]

    active_files = {
        f["relative_path"]
        for f in list_project_files("2026/garden-studio", projects_root=projects_root)
    }
    assert first["file_rel_path"] in active_files


def test_validation_and_missing_project(tmp_path: Path) -> None:
    projects_root, _ = _make_project(tmp_path)

    with pytest.raises(ValueError):
        create_brain_dump("2026/garden-studio", content="   ", projects_root=projects_root)
    with pytest.raises(ValueError):
        create_brain_dump(
            "2026/garden-studio",
            content="body",
            title="x" * 121,
            projects_root=projects_root,
        )
    with pytest.raises(FileNotFoundError):
        create_brain_dump("2026/missing", content="body", projects_root=projects_root)
    with pytest.raises(FileNotFoundError):
        list_brain_dumps("2026/missing", projects_root=projects_root)
    with pytest.raises(SecurityPathError):
        create_brain_dump("../outside", content="body", projects_root=projects_root)

    lot = list_brain_dumps("2026/garden-studio", projects_root=projects_root)
    assert lot == []


def test_long_dump_is_listed_indexed_and_retrieved(tmp_path: Path) -> None:
    projects_root, db_path = _make_project(tmp_path)
    qdrant_path = tmp_path / "qdrant"
    long_body = (
        "Quokka insulation plan: use sheep wool batts between the rafters. "
        + ("Detailed workshop notes about timber storage and ventilation. " * 20)
        + "\n\nFinal reminder: order the quokka insulation before November."
    )
    dump = create_brain_dump(
        "2026/garden-studio",
        title="Long workshop dump",
        content=long_body,
        projects_root=projects_root,
    )

    sync_all_indexes(
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )

    keyword_hits = search_keyword_chunks("quokka insulation", db_path=db_path)
    assert keyword_hits
    assert keyword_hits[0]["file_rel_path"] == dump["file_rel_path"]

    results = hybrid_retrieve(
        "What did I write about quokka insulation?",
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )
    assert results
    assert any(
        r["project_rel_path"] == "2026/garden-studio"
        and r["file_rel_path"] == dump["file_rel_path"]
        for r in results
    )


def test_brain_dump_api_requires_auth_and_round_trips(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))

    client = TestClient(app)

    assert client.get("/api/projects/2026/garden-studio/brain-dumps").status_code == 401

    token = create_session_token("test-user")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        project_resp = client.post(
            "/api/projects",
            json={"display_name": "Garden Studio", "start_year": 2026, "starter_files": ["README.md"]},
            headers=headers,
        )
        assert project_resp.status_code == 200

        create_resp = client.post(
            "/api/projects/2026/garden-studio/brain-dumps",
            json={"title": "API dump", "content": "A long thought saved through the API."},
            headers=headers,
        )
        assert create_resp.status_code == 200
        created = create_resp.json()["brain_dump"]
        assert created["title"] == "API dump"

        list_resp = client.get(
            "/api/projects/2026/garden-studio/brain-dumps",
            headers=headers,
        )
        assert list_resp.status_code == 200
        dumps = list_resp.json()["brain_dumps"]
        assert len(dumps) == 1
        assert dumps[0]["file_rel_path"] == created["file_rel_path"]

        empty_resp = client.post(
            "/api/projects/2026/garden-studio/brain-dumps",
            json={"title": "", "content": "  "},
            headers=headers,
        )
        assert empty_resp.status_code == 400

        missing_resp = client.get(
            "/api/projects/2026/no-such-project/brain-dumps",
            headers=headers,
        )
        assert missing_resp.status_code == 404
    finally:
        revoke_session_token(token)
