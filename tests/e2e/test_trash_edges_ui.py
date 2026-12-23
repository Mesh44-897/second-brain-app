import time

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_brain_dump,
    create_project,
    open_tab,
    open_trash_form,
    select_file,
    setup_account,
    wait_for_file,
)


def _wait_until(condition, timeout: float = 10.0, message: str = "condition") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {message}")


def test_trash_nested_brain_dump_restore_errors_and_destination_conflict(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")
    create_brain_dump(
        page,
        "Trash test dump",
        "Nested brain dump content that must survive trash and restore.",
    )

    project_dir = stack.data_dir / "projects" / "2026" / "garden-studio"
    dump_file = next((project_dir / "brain-dumps").glob("*.md"))
    dump_original = dump_file.read_text(encoding="utf-8")

    select_file(page, r"brain-dumps/.*-trash-test-dump\.md")
    confirm = open_trash_form(page)
    confirm.fill("wrong.md")
    page.get_by_role("button", name="Move to Trash").click()
    expect(page.get_by_text("Confirmation mismatch")).to_be_visible(timeout=20_000)
    assert dump_file.is_file()

    confirm.fill(dump_file.name)
    page.get_by_role("button", name="Move to Trash").click()
    _wait_until(lambda: not dump_file.exists(), message="nested brain dump moved to trash")
    expect(
        page.get_by_text("This project folder currently has no active files.")
    ).to_have_count(0)
    trash_dirs = [p for p in (stack.data_dir / "trash").iterdir() if p.is_dir()]
    assert len(trash_dirs) == 1
    dump_trash_id = trash_dirs[0].name

    open_tab(page, "Recoverable Trash")
    expect(page.get_by_text(f"ID: {dump_trash_id}")).to_be_visible()
    restore_input = page.get_by_label("Trash ID to restore")

    # Nonexistent ID reports a clear API error.
    restore_input.fill("does-not-exist")
    page.get_by_role("button", name="Restore File").click()
    expect(page.get_by_text("Trash item not found: does-not-exist")).to_be_visible(
        timeout=20_000
    )

    # Restore the nested brain dump, then verify replaying the ID fails.
    restore_input.fill(dump_trash_id)
    page.get_by_role("button", name="Restore File").click()
    wait_for_file(dump_file, expected=dump_original)
    expect(page.get_by_text(f"ID: {dump_trash_id}")).to_have_count(0, timeout=20_000)
    restore_input.fill(dump_trash_id)
    page.get_by_role("button", name="Restore File").click()
    expect(page.get_by_text(f"Trash item not found: {dump_trash_id}")).to_be_visible(
        timeout=20_000
    )

    # Destination conflict: trash README, recreate a file at the same path,
    # then restoring must refuse to overwrite the recreated file.
    readme = project_dir / "README.md"
    original_readme = readme.read_text(encoding="utf-8")
    select_file(page, r"^README\.md$")
    expect(page.get_by_label("File content")).to_have_value(original_readme)
    confirm = open_trash_form(page)
    confirm.fill("README.md")
    page.get_by_role("button", name="Move to Trash").click()
    _wait_until(lambda: not readme.exists(), message="README moved to trash")
    open_tab(page, "Recoverable Trash")
    remaining_dirs = [p for p in (stack.data_dir / "trash").iterdir() if p.is_dir()]
    assert len(remaining_dirs) == 1
    readme_trash_id = remaining_dirs[0].name
    expect(page.get_by_text(f"ID: {readme_trash_id}")).to_be_visible()

    recreated = "# Recreated README\n\nDo not overwrite me.\n"
    readme.write_text(recreated, encoding="utf-8")
    restore_input.fill(readme_trash_id)
    page.get_by_role("button", name="Restore File").click()
    expect(
        page.get_by_text("Cannot restore; destination already exists: README.md")
    ).to_be_visible(timeout=20_000)
    assert readme.read_text(encoding="utf-8") == recreated
    assert (stack.data_dir / "trash" / readme_trash_id / "metadata.json").is_file()

    # Once the conflict is removed, the original trashed file restores cleanly.
    readme.unlink()
    restore_input.fill(readme_trash_id)
    page.get_by_role("button", name="Restore File").click()
    wait_for_file(readme, expected=original_readme)
    expect(page.get_by_text(f"ID: {readme_trash_id}")).to_have_count(0, timeout=20_000)
    assert not (stack.data_dir / "trash" / readme_trash_id).exists()
