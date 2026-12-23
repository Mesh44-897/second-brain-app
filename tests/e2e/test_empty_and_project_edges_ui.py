import re

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_project,
    open_approvals,
    open_tab,
    select_file,
    setup_account,
)


def test_empty_workspace_project_validation_cancel_and_options(page, stack) -> None:
    setup_account(page, stack.frontend_url)

    # Fresh account: every workspace area explains what to do next.
    expect(page.get_by_text("No projects yet. Create one below.")).to_be_visible()
    expect(
        page.get_by_text(
            "Create or select a project in the sidebar to browse and edit files."
        )
    ).to_be_visible()
    open_tab(page, "Brain Dump")
    expect(
        page.get_by_text(
            "Create or select a project in the sidebar to save a brain dump."
        )
    ).to_be_visible()
    open_tab(page, "Local AI Chat")
    expect(
        page.locator("p").filter(has_text="Hybrid RAG (FTS5 + Qdrant)").first
    ).to_contain_text("None")
    expect(page.get_by_text("Exclude projects from cross-project search")).to_have_count(0)
    approvals = open_approvals(page)
    expect(approvals.get_by_text("No pending public web searches.")).to_be_visible()
    expect(approvals.get_by_text("No pending file updates.")).to_be_visible()
    open_tab(page, "Recoverable Trash")
    expect(page.get_by_text("Restore Trashed Files")).to_be_visible()
    expect(page.get_by_label("Trash ID to restore")).to_be_visible()

    # Empty display name is rejected before any API call.
    page.get_by_role("button", name="Create", exact=True).click()
    expect(page.get_by_text("Please enter a Display Name.")).to_be_visible()

    # Custom year, description and non-default starter file selection.
    create_project(
        page,
        "Kitchen Remodel",
        "2025/kitchen-remodel",
        year=2025,
        description="Cabinet and lighting notes",
        starter_files=["decisions.md", "measurements.md"],
    )
    project_dir = stack.data_dir / "projects" / "2025" / "kitchen-remodel"
    assert sorted(p.name for p in project_dir.iterdir()) == [
        "decisions.md",
        "measurements.md",
    ]
    expect(page.get_by_role("combobox", name="Active Project")).to_have_value(
        re.compile(r"Kitchen Remodel \(2025/kitchen-remodel\)")
    )
    open_tab(page, "Files & Editor")
    expect(page.get_by_role("combobox", name="Select file")).to_have_value("decisions.md")
    expect(page.get_by_label("File content")).to_have_value(
        "# Kitchen Remodel — Approved Decisions\n\n"
    )
    select_file(page, r"^measurements\.md$")
    expect(page.get_by_label("File content")).to_have_value(
        "# Kitchen Remodel — Measurements\n\n"
    )

    # Cancel creates nothing and keeps the existing project active.
    page.get_by_text("New Project", exact=True).click()
    name_input = page.get_by_label("Display Name")
    expect(name_input).to_be_visible()
    name_input.fill("Scratch Project")
    page.get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(500)
    assert not (stack.data_dir / "projects" / "2025" / "scratch-project").exists()
    expect(page.get_by_role("combobox", name="Active Project")).to_have_value(
        re.compile(r"Kitchen Remodel \(2025/kitchen-remodel\)")
    )

    # Duplicate folder collision is shown clearly and does not alter files.
    if not name_input.is_visible():
        page.get_by_text("New Project", exact=True).click()
    name_input.fill("Kitchen Remodel")
    page.get_by_label("Starting Year").fill("2025")
    page.get_by_role("button", name="Create", exact=True).click()
    expect(
        page.get_by_text(
            re.compile("Destination folder already exists: 2025/kitchen-remodel")
        )
    ).to_be_visible(timeout=20_000)
    expect(
        page.get_by_text("Existing files: decisions.md, measurements.md")
    ).to_be_visible(timeout=20_000)

    # Display names with no letters/numbers are rejected by the backend.
    page.get_by_label("Display Name").fill("!!!")
    page.get_by_role("button", name="Create", exact=True).click()
    expect(
        page.get_by_text("Display name must contain at least one letter or number.")
    ).to_be_visible(timeout=20_000)

    assert sorted(
        p.name for p in (stack.data_dir / "projects" / "2025" / "kitchen-remodel").iterdir()
    ) == ["decisions.md", "measurements.md"]
