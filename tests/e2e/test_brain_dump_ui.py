import re
import time

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_brain_dump,
    create_project,
    open_tab,
    save_current_file,
    select_file,
    setup_account,
    send_chat,
)


def _wait_for_file_contains(path, text: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.is_file() and text in path.read_text(encoding="utf-8"):
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {path} to contain {text!r}")


def test_create_brain_dump_edit_and_retrieve(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    long_body = (
        "Quokka insulation plan: use sheep wool batts between the rafters.\n\n"
        + ("Workshop notes about timber storage, shelves, and ventilation. " * 18)
        + "\n\nFinal reminder: order the quokka insulation before November."
    )
    create_brain_dump(page, "Shed ideas", long_body)
    expect(page.get_by_text("Shed ideas", exact=True).last).to_be_visible()
    expect(page.get_by_text("Quokka insulation plan", exact=False).last).to_be_visible()

    select_file(page, r"brain-dumps/.*shed-ideas\.md")
    expect(page.get_by_label("File content")).to_have_value(
        re.compile("Final reminder: order the quokka insulation")
    )

    dump_file = next(
        (stack.data_dir / "projects" / "2026" / "garden-studio" / "brain-dumps").glob(
            "*shed-ideas.md"
        )
    )
    updated = (
        "---\n"
        "type: brain_dump\n"
        'title: "Shed ideas"\n'
        "created_at: 2026-01-01T00:00:00+00:00\n"
        "---\n\n"
        "# Shed ideas\n\n"
        "Quokka insulation final plan: 200mm sheep wool batts.\n"
    )
    save_current_file(page, updated)
    _wait_for_file_contains(dump_file, "200mm sheep wool batts")
    expect(page.get_by_label("File content")).to_have_value(updated, timeout=20_000)

    # The edited dump is re-listed with the updated excerpt.
    open_tab(page, "Brain Dump")
    expect(
        page.get_by_role("tabpanel", name="Brain Dump")
        .get_by_text("Quokka insulation final plan", exact=False)
        .last
    ).to_be_visible(timeout=20_000)

    send_chat(page, "What did I write about quokka insulation?")
    expect(
        page.get_by_text("Deterministic test reply for: What did I write about quokka insulation?")
    ).to_be_visible(timeout=20_000)
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(chat_panel.get_by_text("Sources retrieved for latest answer")).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/garden-studio/brain-dumps/.*-shed-ideas\.md")
        ).first
    ).to_be_visible()
