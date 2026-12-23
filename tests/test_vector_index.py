from pathlib import Path
from backend.files import trash_project_file, write_project_file
from backend.projects import create_project
from backend.vector_index import search_vector_chunks, sync_vector_index

def _toy_semantic_embed(texts: list[str]) -> list[list[float]]:
    """
    Deterministic 3D embedding helper for fast offline unit tests:
    [wood/gate axis, finance/pension axis, lighting/led axis]
    """
    vectors: list[list[float]] = []
    for text in texts:
        low = text.lower()
        wood = 1.0 if any(w in low for w in ("gate", "timber", "softwood", "wood")) else 0.05
        fin = 1.0 if any(w in low for w in ("pension", "retirement", "isa", "savings")) else 0.05
        led = 1.0 if any(w in low for w in ("led", "lighting", "strip")) else 0.05
        vectors.append([wood, fin, led])
    return vectors

def test_qdrant_local_sync_semantic_search_and_trash_cleanup(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    trash_root = tmp_path / "trash"
    db_path = tmp_path / "vec.db"
    qdrant_path = tmp_path / "qdrant_storage"

    create_project(
        display_name="Pensions",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    create_project(
        display_name="Wooden Gate",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    write_project_file(
        "2026/pensions",
        "README.md",
        "# Workplace Pension\n- Current pot value: £42,500\n",
        projects_root=projects_root,
    )
    write_project_file(
        "2026/wooden-gate",
        "README.md",
        "# Wooden Gate\n- Treated softwood stiles and rails\n",
        projects_root=projects_root,
    )

    stats = sync_vector_index(
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )
    assert stats["indexed_chunks"] == 2

    # Query uses 'retirement fund' (shares zero exact words with 'Workplace Pension')
    hits = search_vector_chunks(
        "What is my retirement fund balance?",
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )
    assert hits[0]["project_rel_path"] == "2026/pensions"

    # Trashing the pensions README removes its vector point on next sync
    trash_project_file(
        "2026/pensions",
        "README.md",
        confirm_filename="README.md",
        projects_root=projects_root,
        trash_root=trash_root,
    )
    sync_vector_index(
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )
    after_trash = search_vector_chunks(
        "retirement fund",
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )
    assert all(h["project_rel_path"] != "2026/pensions" for h in after_trash)
