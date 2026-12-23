from pathlib import Path
from backend.files import write_project_file
from backend.hybrid_search import hybrid_retrieve, sync_all_indexes
from backend.projects import create_project
from tests.test_vector_index import _toy_semantic_embed

def test_hybrid_rrf_combines_sources_and_loads_full_measurements(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "hybrid.db"
    qdrant_path = tmp_path / "qdrant"

    create_project(
        display_name="Wooden Gate Complete",
        start_year=2026,
        starter_files=["README.md", "measurements.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    create_project(
        display_name="Wood in Storage",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    write_project_file(
        "2026/wooden-gate-complete",
        "measurements.md",
        "# Cut List\n- Stiles: 2x 1800mm x 100mm x 45mm softwood\n- Rails: 3x 1000mm x 100mm x 45mm softwood\n",
        projects_root=projects_root,
    )
    write_project_file(
        "2026/wood-in-storage",
        "README.md",
        "# Wood Stock\n- Softwood 100mm x 45mm: 4 lengths at 2400mm\n",
        projects_root=projects_root,
    )

    sync_all_indexes(
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )

    results = hybrid_retrieve(
        "Do I have enough softwood timber for the wooden gate?",
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=_toy_semantic_embed,
    )

    sources = {(r["project_rel_path"], r["file_rel_path"]) for r in results}
    assert ("2026/wooden-gate-complete", "measurements.md") in sources
    assert ("2026/wood-in-storage", "README.md") in sources
