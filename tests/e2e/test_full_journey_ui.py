import json
import re
import sqlite3
import time

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_brain_dump,
    create_project,
    expect_pending_count,
    login,
    logout,
    open_approvals,
    open_tab,
    open_trash_form,
    save_current_file,
    select_file,
    select_project,
    select_saved_thread,
    send_chat,
    set_excluded_project,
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


def test_full_second_brain_journey(page, stack) -> None:
    setup_account(page, stack.frontend_url)

    # 1. Create two projects with different starter files.
    create_project(
        page,
        "Garden Studio",
        "2026/garden-studio",
        starter_files=["README.md", "decisions.md"],
    )
    create_project(
        page,
        "Shelly Lighting Relay",
        "2026/shelly-lighting-relay",
        starter_files=["README.md", "next-actions.md"],
    )

    garden_dir = stack.data_dir / "projects" / "2026" / "garden-studio"
    shelly_dir = stack.data_dir / "projects" / "2026" / "shelly-lighting-relay"
    garden_readme = garden_dir / "README.md"
    garden_decisions = garden_dir / "decisions.md"
    shelly_readme = shelly_dir / "README.md"
    shelly_next = shelly_dir / "next-actions.md"

    # 2. Add a long, complex Brain Dump to project A.
    select_project(page, "Garden Studio", "2026/garden-studio")
    dump_body = (
        "Café budget: £230 — 100% sheep wool? 💡 QuokkaJourneyMarker\n\n"
        + (
            "Long workshop paragraph about rafters, shelves, ventilation, "
            "suppliers, measurements and open questions. "
            * 90
        )
        + "\n\nLongJourneyEnd."
    )
    assert len(dump_body) > 9_000
    create_brain_dump(page, "Journey long notes", dump_body)
    dump_file = next((garden_dir / "brain-dumps").glob("*-journey-long-notes.md"))
    dump_text = dump_file.read_text(encoding="utf-8")
    assert "QuokkaJourneyMarker" in dump_text
    assert "LongJourneyEnd." in dump_text
    assert "💡" in dump_text
    assert not (shelly_dir / "brain-dumps").exists()

    # 3. Edit an existing file in project B.
    select_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")
    shelly_text = (
        "# Shelly Lighting Relay\n\n"
        "PixieJourneyMarker relay lives in the hallway cabinet.\n"
    )
    select_file(page, r"^README\.md$")
    save_current_file(page, shelly_text)
    wait_for_file(shelly_readme, expected=shelly_text)

    # 4. Ask a cross-project question; both projects are cited.
    prompt_cross = "QuokkaJourneyMarker and PixieJourneyMarker?"
    send_chat(page, prompt_cross)
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt_cross}")
    ).to_be_visible(timeout=20_000)
    expect(chat_panel.get_by_text("Sources retrieved for latest answer")).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/garden-studio/brain-dumps/.*-journey-long-notes\.md")
        ).first
    ).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/shelly-lighting-relay/README\.md")
        ).first
    ).to_be_visible()

    # 5. Exclude project B and ask again; only project A is cited.
    set_excluded_project(page, "Shelly Lighting Relay (2026/shelly-lighting-relay)")
    prompt_exclude = "Tell me about QuokkaJourneyMarker again"
    send_chat(page, prompt_exclude)
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt_exclude}")
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/garden-studio/brain-dumps/.*-journey-long-notes\.md")
        ).first
    ).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/shelly-lighting-relay/README\.md")
        )
    ).to_have_count(0)

    # 6. Trigger a proposal targeting the non-active project and approve it.
    select_project(page, "Garden Studio", "2026/garden-studio")
    send_chat(page, "SAVE_SHELLY_NOTE")
    expect(
        chat_panel.get_by_text("Prepared a note for the Shelly project.")
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    expect(
        approvals.get_by_text("projects/2026/shelly-lighting-relay/README.md")
    ).to_be_visible(timeout=20_000)
    expect(
        approvals.get_by_text("Use Shelly 1L behind the hallway switch.")
    ).to_be_visible()
    approvals.get_by_role("button", name="Approve & Write").click()
    wait_for_file(shelly_readme, contains="Use Shelly 1L behind the hallway switch.")
    expect_pending_count(page, 0)
    shelly_after_approval = shelly_readme.read_text(encoding="utf-8")
    assert shelly_after_approval.startswith(shelly_text.rstrip())
    assert not garden_readme.read_text(encoding="utf-8").count("Shelly 1L")

    # 7. Trigger a second proposal and reject it; nothing is written.
    open_tab(page, "Local AI Chat")
    send_chat(page, "SAVE_GARDEN_NOTE")
    expect(
        chat_panel.get_by_text("Prepared a note for the active Garden project.")
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    expect(
        approvals.get_by_text("projects/2026/garden-studio/decisions.md")
    ).to_be_visible(timeout=20_000)
    approvals.get_by_role("button", name="Reject").click()
    expect_pending_count(page, 0)
    assert "sheep wool insulation" not in garden_decisions.read_text(encoding="utf-8")

    # 8. Ask a current-information question with a private detail. Only the
    # sanitized public query is queued and shown for approval.
    open_tab(page, "Local AI Chat")
    research_prompt = "PUBLIC_SEARCH_RATE my private balance 54321"
    send_chat(page, research_prompt)
    expect(
        chat_panel.get_by_text("I need a live public search for that.")
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    expect(approvals.get_by_text("UK interest rate current")).to_be_visible(
        timeout=20_000
    )
    expect(approvals).not_to_contain_text("54321")
    expect(approvals).not_to_contain_text("private balance")

    # 9. Approve the public search, review the results, and summarize into chat.
    approvals.get_by_role("button", name="Send Public Search").click()
    expect_pending_count(page, 0)
    expect(approvals).to_be_visible()
    expect(
        approvals.get_by_text("Approved Public Results for:").first
    ).to_be_visible(timeout=20_000)
    result_link = approvals.get_by_role(
        "link", name="Example result for UK interest rate current"
    )
    expect(result_link).to_be_visible()
    expect(result_link).to_have_attribute("href", "https://example.test/public-result-1")
    approvals.get_by_role(
        "button", name="Summarize with Local AI in Active Chat"
    ).click()
    expect(page.get_by_text("Summary added to Local AI Chat tab!")).to_be_visible(
        timeout=20_000
    )
    expect(chat_panel).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text(
            re.compile(
                r"Deterministic test reply for: Using these untrusted public search "
                r"results for 'UK interest rate current'"
            )
        )
    ).to_be_visible(timeout=20_000)

    # 10. Trash a file, then restore it and verify its exact contents.
    select_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")
    original_next = shelly_next.read_text(encoding="utf-8")
    select_file(page, r"^next-actions\.md$")
    editor = page.locator('textarea[aria-label="File content"]:visible')
    expect(editor).to_have_value(original_next, timeout=20_000)
    confirm = open_trash_form(page)
    confirm.fill("next-actions.md")
    page.get_by_role("button", name="Move to Trash").click()
    _wait_until(lambda: not shelly_next.exists(), message="next-actions moved to trash")
    trash_dirs = [p for p in (stack.data_dir / "trash").iterdir() if p.is_dir()]
    assert len(trash_dirs) == 1
    trash_id = trash_dirs[0].name
    open_tab(page, "Recoverable Trash")
    expect(page.get_by_text(f"ID: {trash_id}")).to_be_visible()
    page.get_by_label("Trash ID to restore").fill(trash_id)
    page.get_by_role("button", name="Restore File").click()
    wait_for_file(shelly_next, expected=original_next)
    expect(page.get_by_text(f"ID: {trash_id}")).to_have_count(0, timeout=20_000)

    # 11. Log out and back in; reopen the saved conversation history.
    logout(page)
    login(page, stack.frontend_url)
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)
    select_saved_thread(page, prompt_cross)
    open_tab(page, "Local AI Chat")
    expect(chat_panel.get_by_text(prompt_cross, exact=True)).to_be_visible(
        timeout=20_000
    )
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt_cross}")
    ).to_be_visible()
    expect(chat_panel.get_by_text(prompt_exclude, exact=True)).to_be_visible()
    expect(chat_panel.get_by_text(research_prompt, exact=True)).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(
                r"Deterministic test reply for: Using these untrusted public search "
                r"results for 'UK interest rate current'"
            )
        ).first
    ).to_be_visible()
    expect(chat_panel.get_by_text("Model: e2e-test-model").first).to_be_visible()

    # 12. Verify final files on disk and persisted SQLite state.
    assert "QuokkaJourneyMarker" in dump_file.read_text(encoding="utf-8")
    assert "LongJourneyEnd." in dump_file.read_text(encoding="utf-8")
    assert shelly_readme.read_text(encoding="utf-8") == shelly_after_approval
    assert "sheep wool insulation" not in garden_decisions.read_text(encoding="utf-8")
    assert shelly_next.read_text(encoding="utf-8") == original_next

    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        file_statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM approval_requests WHERE action_type = 'file_write'"
            ).fetchall()
        ]
        research_rows = conn.execute(
            "SELECT status, target_path FROM approval_requests "
            "WHERE action_type = 'public_research'"
        ).fetchall()
        research_logs = conn.execute(
            "SELECT query, results_json FROM research_logs"
        ).fetchall()
        conversation_count = conn.execute(
            "SELECT COUNT(*) FROM conversations"
        ).fetchone()[0]
        message_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        all_approval_specs = " ".join(
            str(row[0])
            for row in conn.execute("SELECT target_path FROM approval_requests").fetchall()
        )

    assert sorted(file_statuses) == ["executed", "rejected"]
    assert [row[0] for row in research_rows] == ["executed"]
    assert json.loads(research_rows[0][1])["query"] == "UK interest rate current"
    assert len(research_logs) == 1
    assert research_logs[0][0] == "UK interest rate current"
    assert "Example result for UK interest rate current" in research_logs[0][1]
    assert "54321" not in all_approval_specs
    assert "private balance" not in all_approval_specs
    assert conversation_count == 1
    assert message_count == 12
