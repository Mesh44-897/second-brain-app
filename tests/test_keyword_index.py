from pathlib import Path
from backend.files import trash_project_file, write_project_file
from backend.keyword_index import search_keyword_chunks, sync_keyword_index
from backend.projects import create_project

def test_fts5_sync_search_external_edits_and_trash_exclusion(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    trash_root = tmp_path / "trash"
    db_path = tmp_path / "fts.db"

    gate_proj = create_project(
        display_name="Wooden Gate",
        start_year=2026,
        starter_files=["README.md", "measurements.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    wood_proj = create_project(
        display_name="Wood in Storage",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    write_project_file(
        "2026/wooden-gate",
        "measurements.md",
        "# Cut List\n- Stiles: 2 pieces 1800mm x 100mm x 45mm treated softwood\n",
        projects_root=projects_root,
    )
    write_project_file(
        "2026/wood-in-storage",
        "README.md",
        "# Storage\n- Treated softwood 100mm x 45mm: 4 lengths at 2400mm\n",
        projects_root=projects_root,
    )
    # Unsupported binary attachment should be safely reported as skipped
    (projects_root / "2026" / "wooden-gate" / "sketch.pdf").write_bytes(b"%PDF-1.4")

    stats = sync_keyword_index(projects_root=projects_root, db_path=db_path)
    assert stats["indexed_files"] == 3
    assert "2026/wooden-gate/sketch.pdf" in stats["skipped_unsupported"]

    # Cross-project search finds both projects
    hits = search_keyword_chunks("softwood 45mm", db_path=db_path)
    hit_projects = {h["project_rel_path"] for h in hits}
    assert hit_projects == {"2026/wooden-gate", "2026/wood-in-storage"}

    # Project exclusion hides wooden-gate from results
    filtered = search_keyword_chunks(
        "softwood 45mm",
        excluded_project_ids=[gate_proj["id"]],
        db_path=db_path,
    )
    assert {h["project_rel_path"] for h in filtered} == {"2026/wood-in-storage"}

    # External edit on disk updates search index on next sync
    (projects_root / "2026" / "wood-in-storage" / "README.md").write_text(
        "# Storage\n- Oak timber beams: 6 lengths\n",
        encoding="utf-8",
    )
    sync_keyword_index(projects_root=projects_root, db_path=db_path)
    assert search_keyword_chunks("Oak timber", db_path=db_path)[0]["project_rel_path"] == "2026/wood-in-storage"

    # Trashed file is automatically removed from active search
    trash_project_file(
        "2026/wooden-gate",
        "measurements.md",
        confirm_filename="measurements.md",
        projects_root=projects_root,
        trash_root=trash_root,
    )
    sync_keyword_index(projects_root=projects_root, db_path=db_path)
    assert search_keyword_chunks("1800mm", db_path=db_path) == []
