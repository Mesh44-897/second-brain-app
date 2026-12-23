import re
import time
from pathlib import Path

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_project,
    login,
    logout,
    open_tab,
    save_current_file,
    select_project,
    select_saved_thread,
    send_chat,
    set_excluded_project,
    setup_account,
)


def _wait_for_file(path: Path, expected: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.is_file() and path.read_text(encoding="utf-8") == expected:
            return
        time.sleep(0.2)
    raise AssertionError(f"File {path} did not reach expected content")


def test_private_search_sources_exclusion_and_persistent_conversation(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")
    create_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")

    garden_readme = stack.data_dir / "projects" / "2026" / "garden-studio" / "README.md"
    shelly_readme = stack.data_dir / "projects" / "2026" / "shelly-lighting-relay" / "README.md"
    garden_text = "# Garden Studio\n\nQuokka insulation lives in the garden studio.\n"
    shelly_text = "# Shelly Lighting Relay\n\nPixie relay lives in the hallway cabinet.\n"

    select_project(page, "Garden Studio", "2026/garden-studio")
    open_tab(page, "Files & Editor")
    save_current_file(page, garden_text)
    _wait_for_file(garden_readme, garden_text)

    select_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")
    open_tab(page, "Files & Editor")
    save_current_file(page, shelly_text)
    _wait_for_file(shelly_readme, shelly_text)

    prompt_one = "Tell me about quokka insulation and pixie relay"
    send_chat(page, prompt_one)
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt_one}")
    ).to_be_visible(timeout=20_000)
    expect(chat_panel.get_by_text("Sources retrieved for latest answer")).to_be_visible()
    expect(
        chat_panel.get_by_text(re.compile(r"projects/2026/garden-studio/README\.md")).first
    ).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/shelly-lighting-relay/README\.md")
        ).first
    ).to_be_visible()

    # No public web-search request should exist for a private local query.
    open_tab(page, "Pending Approvals")
    approvals_panel = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(approvals_panel.get_by_text("No pending public web searches.")).to_be_visible()

    # Exclude Shelly from the next turn; only Garden should be cited.
    open_tab(page, "Local AI Chat")
    set_excluded_project(page, "Shelly Lighting Relay (2026/shelly-lighting-relay)")
    expect(
        chat_panel.get_by_text(
            "Excluded projects are omitted from retrieved notes and earlier "
            "conversation history for this turn."
        )
    ).to_be_visible(timeout=20_000)
    prompt_two = "Tell me about quokka insulation again"
    send_chat(page, prompt_two)
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt_two}")
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text(re.compile(r"projects/2026/garden-studio/README\.md")).first
    ).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/shelly-lighting-relay/README\.md")
        )
    ).to_have_count(0)

    # With exclusions active, prior chat history is withheld from the model so
    # it cannot reuse facts from an excluded project's earlier answer.
    history_prompt = "ANY_HISTORY_CHECK"
    send_chat(page, history_prompt)
    expect(
        chat_panel.get_by_text("No earlier context available.")
    ).to_be_visible(timeout=20_000)

    # Conversation survives logout/login and can be reopened from the sidebar.
    logout(page)
    login(page, stack.frontend_url)
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)
    select_saved_thread(page, prompt_one)
    open_tab(page, "Local AI Chat")
    expect(chat_panel.get_by_text(prompt_one, exact=True)).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt_one}")
    ).to_be_visible()
    expect(chat_panel.get_by_text("Model: e2e-test-model").first).to_be_visible()
