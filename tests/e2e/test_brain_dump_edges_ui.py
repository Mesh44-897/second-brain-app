import re

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_brain_dump,
    create_project,
    login,
    logout,
    open_tab,
    select_project,
    setup_account,
)


def test_brain_dump_untitled_long_unicode_and_project_targeting(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")
    create_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")

    select_project(page, "Garden Studio", "2026/garden-studio")
    long_body = (
        "Café notes: £230 budget — 100% timber? 💡\n\n"
        + (
            "Long unstructured workshop paragraph about shelves, rafters, "
            "suppliers, measurements and follow-up questions. "
            * 80
        )
        + "\n\nFinal marker LongDumpEnd9876."
    )
    assert len(long_body) > 8_000
    create_brain_dump(page, "", long_body)

    garden_dumps_dir = (
        stack.data_dir / "projects" / "2026" / "garden-studio" / "brain-dumps"
    )
    garden_files = sorted(garden_dumps_dir.glob("*.md"))
    assert len(garden_files) == 1
    assert garden_files[0].name.endswith("-brain-dump.md")
    garden_text = garden_files[0].read_text(encoding="utf-8")
    assert "type: brain_dump" in garden_text
    assert "# Brain Dump — " in garden_text
    assert "LongDumpEnd9876." in garden_text
    assert "💡" in garden_text
    assert not (
        stack.data_dir / "projects" / "2026" / "shelly-lighting-relay" / "brain-dumps"
    ).exists()

    expect(
        page.get_by_role("tabpanel", name="Brain Dump")
        .get_by_text(re.compile(r"^Brain Dump — "))
        .first
    ).to_be_visible()

    # Whitespace-only content is rejected without creating another file.
    open_tab(page, "Brain Dump")
    page.get_by_label("Brain dump", exact=True).fill("   \n\t  ")
    page.get_by_role("button", name="Save Brain Dump").click()
    expect(page.get_by_text("Write something before saving your brain dump.")).to_be_visible()
    assert len(list(garden_dumps_dir.glob("*.md"))) == 1

    # Switching active project targets a separate project folder.
    select_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")
    shelly_title = "Shelly: relay / notes & ideas! 💡"
    shelly_body = "£ 230V — café relay note.\nShellyMarker4242"
    create_brain_dump(page, shelly_title, shelly_body)

    shelly_dumps_dir = (
        stack.data_dir / "projects" / "2026" / "shelly-lighting-relay" / "brain-dumps"
    )
    shelly_files = sorted(shelly_dumps_dir.glob("*.md"))
    assert len(shelly_files) == 1
    assert shelly_files[0].name.endswith("-shelly-relay-notes-ideas.md")
    shelly_text = shelly_files[0].read_text(encoding="utf-8")
    assert f"# {shelly_title}" in shelly_text
    assert "ShellyMarker4242" in shelly_text
    assert "£ 230V — café relay note." in shelly_text
    assert len(list(garden_dumps_dir.glob("*.md"))) == 1
    expect(
        page.get_by_role("tabpanel", name="Brain Dump")
        .get_by_text(shelly_title, exact=True)
        .first
    ).to_be_visible()

    # Dumps persist across logout/login and remain scoped to their project.
    logout(page)
    login(page, stack.frontend_url)
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)
    select_project(page, "Garden Studio", "2026/garden-studio")
    open_tab(page, "Brain Dump")
    garden_panel = page.get_by_role("tabpanel", name="Brain Dump")
    expect(garden_panel.get_by_text(re.compile(r"^Brain Dump — ")).first).to_be_visible()
    expect(garden_panel.get_by_text(shelly_title, exact=True)).to_have_count(0)

    select_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")
    open_tab(page, "Brain Dump")
    shelly_panel = page.get_by_role("tabpanel", name="Brain Dump")
    expect(shelly_panel.get_by_text(shelly_title, exact=True).first).to_be_visible()
    expect(shelly_panel.get_by_text("ShellyMarker4242", exact=False).first).to_be_visible()
