import json
import re
import sqlite3

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_brain_dump,
    create_project,
    expect_pending_count,
    open_approvals,
    open_tab,
    select_project,
    send_chat,
    setup_account,
)


def _open_delete_project(page):
    confirm = page.get_by_label("Confirm project name")
    if not confirm.is_visible():
        page.get_by_text("Delete Project", exact=True).click()
    expect(confirm).to_be_visible(timeout=20_000)
    return confirm


def test_delete_project_ui_confirmation_trash_cleanup_and_chat_kept(
    page, stack
) -> None:
    setup_account(page, stack.frontend_url)
    create_project(
        page,
        "Garden Studio",
        "2026/garden-studio",
        starter_files=["README.md", "decisions.md"],
    )
    create_project(
        page,
        "Workshop Bench",
        "2026/workshop-bench",
        starter_files=["README.md"],
    )
    select_project(page, "Garden Studio", "2026/garden-studio")

    create_brain_dump(
        page,
        "Lavender notes",
        "LavenderGardenMarker stored in this garden studio note.",
    )
    send_chat(page, "SAVE_GARDEN_NOTE")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text("Prepared a note for the active Garden project.")
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 1)

    confirm = _open_delete_project(page)
    delete_button = page.get_by_role(
        "button", name="Delete Project Permanently", exact=True
    )
    expect(delete_button).to_be_disabled()
    confirm.fill("Garden")
    confirm.press("Tab")
    expect(delete_button).to_be_disabled()
    confirm.fill("Garden Studio")
    confirm.press("Tab")
    expect(delete_button).to_be_enabled(timeout=20_000)
    delete_button.click()

    expect(
        page.get_by_text(
            re.compile(r"Deleted project 'Garden Studio'\. Recoverable trash: ")
        )
    ).to_be_visible(timeout=30_000)
    combobox = page.get_by_role("combobox", name="Active Project")
    expect(combobox).to_have_value(
        re.compile(r"Workshop Bench \(2026/workshop-bench\)")
    )
    combobox.click()
    expect(
        page.locator('[role="option"]').filter(has_text="Workshop Bench")
    ).to_be_visible(timeout=20_000)
    expect(
        page.locator('[role="option"]').filter(has_text="Garden Studio")
    ).to_have_count(0)
    page.keyboard.press("Escape")

    garden_dir = stack.data_dir / "projects" / "2026" / "garden-studio"
    workshop_dir = stack.data_dir / "projects" / "2026" / "workshop-bench"
    assert not garden_dir.exists()
    assert (workshop_dir / "README.md").is_file()

    trash_items = [
        path
        for path in (stack.data_dir / "trash" / "projects").iterdir()
        if path.is_dir()
    ]
    assert len(trash_items) == 1
    trash_item = trash_items[0]
    assert (trash_item / "garden-studio" / "README.md").is_file()
    trashed_dumps = list((trash_item / "garden-studio" / "brain-dumps").glob("*.md"))
    assert len(trashed_dumps) == 1
    assert "LavenderGardenMarker" in trashed_dumps[0].read_text(encoding="utf-8")
    metadata = json.loads((trash_item / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["display_name"] == "Garden Studio"
    assert metadata["project_rel_path"] == "2026/garden-studio"
    assert metadata["folder_moved"] is True
    assert metadata["trashed_folder"] == "garden-studio"

    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        assert conn.execute("SELECT display_name FROM projects").fetchall() == [
            ("Workshop Bench",)
        ]
        assert conn.execute(
            "SELECT COUNT(*) FROM chunks_fts WHERE project_rel_path = ?",
            ("2026/garden-studio",),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM indexed_files WHERE project_rel_path = ?",
            ("2026/garden-studio",),
        ).fetchone()[0] == 0
        assert conn.execute(
            """
            SELECT COUNT(*) FROM approval_requests
            WHERE action_type = 'file_write' AND status = 'pending'
            """
        ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content = 'SAVE_GARDEN_NOTE'"
        ).fetchone()[0] == 1

    # The existing chat thread is preserved after deleting the project.
    open_tab(page, "Local AI Chat")
    expect(chat_panel.get_by_text("SAVE_GARDEN_NOTE", exact=True)).to_be_visible(
        timeout=20_000
    )
    expect(
        chat_panel.get_by_text("Prepared a note for the active Garden project.")
    ).to_be_visible()
    expect_pending_count(page, 0)
    approvals = open_approvals(page)
    expect(approvals.get_by_text("No pending file updates.")).to_be_visible(
        timeout=20_000
    )


def test_delete_last_project_ui_shows_empty_state_and_can_create_again(
    page, stack
) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Solo Project", "2026/solo-project")

    confirm = _open_delete_project(page)
    delete_button = page.get_by_role(
        "button", name="Delete Project Permanently", exact=True
    )
    confirm.fill("Solo Project")
    confirm.press("Tab")
    expect(delete_button).to_be_enabled(timeout=20_000)
    delete_button.click()

    expect(
        page.get_by_text(
            re.compile(r"Deleted project 'Solo Project'\. Recoverable trash: ")
        )
    ).to_be_visible(timeout=30_000)
    expect(page.get_by_text("No projects yet. Create one below.")).to_be_visible()
    expect(
        page.get_by_text(
            "Create or select a project in the sidebar to browse and edit files."
        )
    ).to_be_visible()
    expect(page.get_by_label("Display Name")).to_be_visible()
    expect(
        page.get_by_role(
            "button", name="Delete Project Permanently", exact=True
        )
    ).to_have_count(0)

    solo_dir = stack.data_dir / "projects" / "2026" / "solo-project"
    assert not solo_dir.exists()
    assert not (stack.data_dir / "projects" / "2026").exists()
    trash_items = [
        path
        for path in (stack.data_dir / "trash" / "projects").iterdir()
        if path.is_dir()
    ]
    assert len(trash_items) == 1
    assert (trash_items[0] / "solo-project" / "README.md").is_file()

    # The workspace remains usable for creating a fresh project.
    create_project(page, "Fresh Start", "2026/fresh-start")
    assert (
        stack.data_dir / "projects" / "2026" / "fresh-start" / "README.md"
    ).is_file()
    expect(page.get_by_role("combobox", name="Active Project")).to_have_value(
        re.compile(r"Fresh Start \(2026/fresh-start\)")
    )
    expect(page.get_by_text("Deleted project 'Solo Project'")).to_have_count(0)
