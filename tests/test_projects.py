from pathlib import Path
import pytest

from backend.projects import (
    ProjectConflictError,
    SecurityPathError,
    create_project,
    list_projects,
    resolve_safe_path,
    slugify,
)


def test_slugify_formats_names() -> None:
    assert slugify("LED lighting") == "led-lighting"
    assert slugify("  Wooden Gate (Front)  ") == "wooden-gate-front"


def test_resolve_safe_path_blocks_traversal_and_symlinks(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("top secret", encoding="utf-8")

    # Block '..' traversal
    with pytest.raises(SecurityPathError):
        resolve_safe_path("../secret.txt", root=projects_root)

    # Block absolute paths
    with pytest.raises(SecurityPathError):
        resolve_safe_path("/etc/passwd", root=projects_root)

    # Block symlinks inside projects root
    symlink_path = projects_root / "escape-link"
    symlink_path.symlink_to(outside_file)
    with pytest.raises(SecurityPathError):
        resolve_safe_path("escape-link", root=projects_root)


def test_create_and_list_project_and_prevent_overwrite(tmp_path: Path) -> None:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "test.db"

    created = create_project(
        display_name="LED lighting",
        start_year=2026,
        description="Under-cabinet kitchen LED strips.",
        starter_files=["README.md", "decisions.md"],
        projects_root=projects_root,
        db_path=db_path,
    )

    assert created["relative_path"] == "2026/led-lighting"
    assert created["is_private"] is True
    assert (projects_root / "2026" / "led-lighting" / "README.md").is_file()
    assert (projects_root / "2026" / "led-lighting" / "decisions.md").is_file()

    # Verify list_projects returns the registered record
    all_projects = list_projects(db_path=db_path)
    assert len(all_projects) == 1
    assert all_projects[0]["display_name"] == "LED lighting"

    # Attempt to create the exact same project again -> must raise conflict error
    with pytest.raises(ProjectConflictError) as exc_info:
        create_project(
            display_name="LED lighting",
            start_year=2026,
            projects_root=projects_root,
            db_path=db_path,
        )
    assert "README.md" in exc_info.value.existing_files



