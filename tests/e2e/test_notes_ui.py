import json
import re
import sqlite3
import time

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    open_tab,
    send_chat,
    setup_account,
)


def _wait_until(condition, timeout: float = 15.0, message: str = "condition") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {message}")


def _open_expander(page, title: str) -> None:
    toggle = page.get_by_text(title, exact=True)
    if toggle.is_visible():
        toggle.click()
    page.wait_for_timeout(300)


def _read_notes_state(stack) -> dict:
    return json.loads(stack.notes_state_path.read_text(encoding="utf-8"))


def _write_notes_state(stack, state: dict) -> None:
    stack.notes_state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _notes_panel(page):
    return page.get_by_role("tabpanel", name=re.compile("^Apple Notes"))


def _refresh_notes(page) -> None:
    open_tab(page, "Apple Notes")
    panel = _notes_panel(page)
    expect(panel.get_by_role("button", name="Refresh Notes")).to_be_visible(
        timeout=20_000
    )
    panel.get_by_role("button", name="Refresh Notes").click()
    expect(panel.get_by_text(re.compile("Refreshed Apple Notes:"))).to_be_visible(
        timeout=30_000
    )


def test_notes_tab_tree_folders_refresh_and_proposals(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    _refresh_notes(page)

    panel = _notes_panel(page)
    expect(
        panel.get_by_text(
            "Apple Notes connection healthy. Notes.app remains the source of truth."
        )
    ).to_be_visible(timeout=20_000)
    expect(panel.get_by_text("Total Notes")).to_be_visible()
    expect(panel.get_by_text("Locked (not indexed)")).to_be_visible()
    expect(panel.get_by_text("Notes with Attachments", exact=True)).to_be_visible()
    expect(
        panel.get_by_role("button", name="iCloud (5)", exact=True)
    ).to_be_visible()
    expect(
        panel.get_by_role("button", name="Google (1)", exact=True)
    ).to_be_visible()
    expect(panel.get_by_text("Recent Apple Notes (read-only)")).to_have_count(0)

    # The tree shows accounts and all nested folders expanded by default,
    # including empty ones, with exact names and direct-note counts.
    expect(panel.get_by_role("button", name="Notes (3)", exact=True)).to_be_visible(
        timeout=20_000
    )
    expect(panel.get_by_role("button", name="Hall (1)", exact=True)).to_be_visible()
    expect(panel.get_by_role("button", name="Empty (0)", exact=True)).to_be_visible()
    expect(
        panel.get_by_role("button", name="X% Archive (0)", exact=True)
    ).to_be_visible()
    expect(panel.get_by_role("button", name="Projects (0)", exact=True)).to_be_visible()
    expect(
        panel.get_by_role(
            "button",
            name="11th Sept - Planning Meeting (1)",
            exact=True,
        )
    ).to_be_visible()

    # A folder toggle collapses only that folder's branch and can reopen it.
    notes_toggle = panel.locator(
        ".st-key-note_folder_toggle_acct-icloud_folder-notes button:visible"
    )
    notes_toggle.click()
    expect(panel.get_by_role("button", name="Hall (1)", exact=True)).to_have_count(0)
    expect(
        panel.get_by_role("button", name="11th Sept - Planning Meeting (1)", exact=True)
    ).to_be_visible()
    notes_toggle.click()
    expect(panel.get_by_role("button", name="Hall (1)", exact=True)).to_be_visible()

    # Account root lists all live account notes with full unencoded folder paths.
    project_label = re.compile(
        r"^Project Notes · \x2fX% Archive\x2fProjects\x2f"
        r"11th Sept - Planning Meeting"
    )
    project_button = panel.get_by_role("button", name=project_label)
    expect(project_button).to_be_visible(timeout=20_000)
    expect(
        panel.get_by_role("button", name=re.compile(r"^Hall Note · \x2fNotes\x2fHall"))
    ).to_be_visible()
    expect(panel).not_to_contain_text("Locked Diary")
    expect(panel).not_to_contain_text("Old Draft")

    # Selecting a nested note keeps the tree expanded and shows its path.
    project_button.click()
    deep_path = "/X% Archive/Projects/11th Sept - Planning Meeting"
    expect(
        panel.get_by_role("heading", name=deep_path, exact=True)
    ).to_be_visible(timeout=20_000)
    expect(
        panel.get_by_text(re.compile(r"iCloud · \x2fX% Archive\x2fProjects\x2f"))
    ).to_be_visible()
    expect(
        panel.get_by_role("button", name="Projects (0)", exact=True)
    ).to_be_visible()
    expect(
        panel.get_by_role(
            "button",
            name="11th Sept - Planning Meeting (1)",
            exact=True,
        )
    ).to_be_visible()
    expect(panel.get_by_role("button", name="Hall (1)", exact=True)).to_be_visible()
    expect(
        panel.get_by_role("button", name="Hall Note · \x2fNotes\x2fHall")
    ).to_have_count(0)

    # Clicking a folder shows only its direct notes, not descendant notes.
    panel.get_by_role("button", name="Notes (3)", exact=True).click()
    expect(
        panel.get_by_role("heading", name="/Notes", exact=True)
    ).to_be_visible(timeout=20_000)
    expect(
        panel.get_by_role("button", name=re.compile(r"^Garden Plans · \x2fNotes"))
    ).to_be_visible()
    expect(
        panel.get_by_role("button", name=re.compile(r"^Photo Note · 1 attachment"))
    ).to_be_visible()
    expect(
        panel.get_by_role("button", name=re.compile(r"^Hall Note"))
    ).to_have_count(0)
    expect(panel.get_by_role("button", name="Hall (1)", exact=True)).to_be_visible()
    expect(panel.get_by_role("button", name="Projects (0)", exact=True)).to_be_visible()

    panel.get_by_role("button", name="Hall (1)", exact=True).click()
    expect(
        panel.get_by_role("heading", name="/Notes/Hall", exact=True)
    ).to_be_visible(timeout=20_000)
    expect(
        panel.get_by_role("button", name=re.compile(r"^Hall Note · \x2fNotes\x2fHall"))
    ).to_be_visible()
    expect(
        panel.get_by_role("button", name=re.compile(r"^Garden Plans"))
    ).to_have_count(0)

    # New note defaults to the selected folder and approval shows account + path.
    _open_expander(page, "Propose New Apple Note")
    folder_select = panel.get_by_role("combobox", name="Account / Folder")
    expect(folder_select).to_have_value("iCloud · /Notes/Hall", timeout=20_000)
    page.get_by_role("textbox", name="New note title", exact=True).fill("Notes UI Proposal")
    page.get_by_role("textbox", name="New note content", exact=True).fill("First line\nSecond line")
    page.get_by_role("button", name="Propose New Note").click()
    expect(
        page.get_by_text(
            "Prepared Apple Notes create proposal. Review it in Pending Approvals."
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )
    assert not any(
        note["title"] == "Notes UI Proposal" for note in _read_notes_state(stack)["notes"]
    )

    open_tab(page, "Pending Approvals")
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(approvals.get_by_text("Apple Notes Write Proposals")).to_be_visible(
        timeout=20_000
    )
    expect(approvals.get_by_text("Create Apple Note")).to_be_visible()
    expect(
        approvals.get_by_text(
            "Apple Notes / iCloud · /Notes/Hall / Notes UI Proposal",
            exact=True,
        )
    ).to_be_visible()
    expect(approvals.get_by_text("First line", exact=False)).to_be_visible()
    approvals.get_by_role("button", name="Approve Apple Notes Change").click()
    _wait_until(
        lambda: any(
            note["title"] == "Notes UI Proposal"
            for note in _read_notes_state(stack)["notes"]
        ),
        message="approved Apple Note created in fake Notes state",
    )
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    expect(
        approvals.get_by_text(
            re.compile("Approved and executed Apple Notes change \\(note_create\\)")
        )
    ).to_be_visible(timeout=20_000)
    created_note = next(
        note
        for note in _read_notes_state(stack)["notes"]
        if note["title"] == "Notes UI Proposal"
    )
    assert created_note["folder_id"] == "folder-hall"

    # Delete proposal shows recoverable destinations and reject leaves note intact.
    open_tab(page, "Apple Notes")
    panel = _notes_panel(page)
    panel.get_by_role("button", name="Notes (3)", exact=True).click()
    garden_button = panel.get_by_role(
        "button", name=re.compile(r"^Garden Plans · \x2fNotes")
    )
    expect(garden_button).to_be_visible(timeout=20_000)
    garden_button.click()
    expect(
        panel.get_by_role("textbox", name="Edit current body", exact=True)
    ).to_be_visible(timeout=20_000)
    _open_expander(page, "Move Selected Note to Trash")
    page.get_by_role("button", name="Propose Note Delete").click()
    expect(
        page.get_by_text(
            re.compile("Prepared Apple Notes delete proposal")
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(approvals.get_by_text("Move Apple Note to Trash")).to_be_visible(
        timeout=20_000
    )
    expect(
        approvals.get_by_text(
            "Apple Notes / iCloud · /Notes / Garden Plans",
            exact=True,
        )
    ).to_be_visible()
    expect(
        approvals.get_by_text(
            "Apple Notes / iCloud / Recently Deleted (fallback: Second Brain Trash in iCloud)",
            exact=False,
        )
    ).to_be_visible()
    approvals.get_by_role("button", name="Reject").click()
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    garden = next(
        note for note in _read_notes_state(stack)["notes"] if note["title"] == "Garden Plans"
    )
    assert garden["folder"] == "Notes"

    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM approval_requests "
                "WHERE action_type IN ('note_create', 'note_delete') "
                "ORDER BY created_at"
            ).fetchall()
        ]
    assert statuses == ["executed", "rejected"]


def test_notes_tab_loads_current_body_edit_append_and_reloads_after_refresh(
    page, stack
) -> None:
    setup_account(page, stack.frontend_url)
    _refresh_notes(page)

    panel = _notes_panel(page)
    expect(
        panel.get_by_text("Amend an Apple Note (requires approval)")
    ).to_be_visible(timeout=20_000)
    expect(
        panel.get_by_role("button", name="Notes (3)", exact=True)
    ).to_be_visible(timeout=20_000)
    panel.get_by_role("button", name="Notes (3)", exact=True).click()
    expect(
        panel.get_by_role("heading", name="/Notes", exact=True)
    ).to_be_visible(timeout=20_000)
    panel.get_by_role(
        "button", name=re.compile(r"^Garden Plans · \x2fNotes")
    ).click()
    expect(
        panel.get_by_text(re.compile(r"iCloud · \x2fNotes \| modified"))
    ).to_be_visible(timeout=20_000)
    current_editor = panel.get_by_role(
        "textbox", name="Edit current body", exact=True
    )
    expect(current_editor).to_have_value(
        re.compile(
            r"Use sheep wool insulation on the south wall\.\n\[x\] Order sheathing"
        ),
        timeout=20_000,
    )

    # Replace-mode edit starts from loaded current content and goes to approval.
    current_editor.fill(
        "Use hemp insulation on the south wall.\n[x] Order sheathing"
    )
    panel.get_by_role("button", name="Propose Note Edit").click()
    expect(
        page.get_by_text(
            "Prepared Apple Notes edit proposal. Review it in Pending Approvals."
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )

    open_tab(page, "Pending Approvals")
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(approvals.get_by_text("Edit Apple Note")).to_be_visible(timeout=20_000)
    expect(
        approvals.get_by_text(
            "Replace mode: replaces the full note body", exact=False
        )
    ).to_be_visible()
    expect(
        approvals.get_by_text(
            re.compile("Use hemp insulation on the south wall"), exact=False
        ).first
    ).to_be_visible()
    approvals.get_by_role("button", name="Approve Apple Notes Change").click()
    _wait_until(
        lambda: any(
            note["id"] == "x-coredata://fake/ICNote/garden-plans"
            and "hemp insulation" in note["body_html"]
            for note in _read_notes_state(stack)["notes"]
        ),
        message="approved Apple Note edit updated fake Notes state",
    )
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )

    # Refresh reloads the edited body into the editor.
    _refresh_notes(page)
    panel = _notes_panel(page)
    expect(
        panel.get_by_role("textbox", name="Edit current body", exact=True)
    ).to_have_value(
        re.compile("Use hemp insulation on the south wall"), timeout=20_000
    )

    # Append mode shows the kept body, adds text, and creates an approval.
    amend_radio = panel.locator('[data-testid="stRadio"]').filter(
        has_text="Amendment type"
    )
    amend_radio.locator("label").filter(
        has_text=re.compile(r"^Append to current body$")
    ).click()
    expect(panel.get_by_text("Current note body (kept as-is):")).to_be_visible(
        timeout=20_000
    )
    expect(
        panel.get_by_text(re.compile("Use hemp insulation on the south wall")).first
    ).to_be_visible(timeout=20_000)
    panel.get_by_role("textbox", name="Text to append", exact=True).fill(
        "Add a door seal."
    )
    panel.get_by_role("button", name="Propose Append to Note").click()
    expect(
        page.get_by_text(
            "Prepared Apple Notes append proposal. Review it in Pending Approvals."
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )

    open_tab(page, "Pending Approvals")
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(approvals.get_by_text("Append to Apple Note")).to_be_visible(
        timeout=20_000
    )
    expect(approvals.get_by_text("Text to append:", exact=True)).to_be_visible()
    expect(approvals.get_by_text("Add a door seal.").first).to_be_visible()
    expect(
        approvals.get_by_text("Final note body:", exact=True)
    ).to_be_visible()
    approvals.get_by_role("button", name="Approve Apple Notes Change").click()
    _wait_until(
        lambda: any(
            note["id"] == "x-coredata://fake/ICNote/garden-plans"
            and "hemp insulation" in note["body_html"]
            and "Add a door seal." in note["body_html"]
            for note in _read_notes_state(stack)["notes"]
        ),
        message="approved Apple Note append updated fake Notes state",
    )
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    garden = next(
        note
        for note in _read_notes_state(stack)["notes"]
        if note["id"] == "x-coredata://fake/ICNote/garden-plans"
    )
    assert garden["title"] == "Garden Plans"
    assert garden["body_html"].count("<h1>Garden Plans</h1>") == 1
    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM approval_requests "
                "WHERE action_type = 'note_update' ORDER BY created_at"
            ).fetchall()
        ]
    assert statuses == ["executed", "executed"]


def test_notes_attachment_safe_edit_ui_snapshot_and_verification(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    _refresh_notes(page)

    panel = _notes_panel(page)
    panel.get_by_role("button", name="Notes (3)", exact=True).click()
    expect(
        panel.get_by_role("heading", name="/Notes", exact=True)
    ).to_be_visible(timeout=20_000)
    panel.get_by_role(
        "button", name=re.compile(r"^Photo Note · 1 attachment\(s\) · \x2fNotes")
    ).click()

    expect(
        panel.get_by_text(
            "Attachments are locked in place. Edit only the text segments; "
            "images and PDFs stay untouched."
        )
    ).to_be_visible(timeout=20_000)
    expect(panel.get_by_text("Locked attachments: [Image: gate.png]")).to_be_visible()
    expect(panel.get_by_text("Locked position: [Image: gate.png]")).to_be_visible()
    expect(panel).not_to_contain_text("AAAA")
    expect(panel).not_to_contain_text("data:image")

    segment_one = panel.get_by_role("textbox", name="Text segment 1", exact=True)
    segment_two = panel.get_by_role("textbox", name="Text segment 2", exact=True)
    expect(segment_one).to_have_value("Oak gate measurement 900mm", timeout=20_000)
    expect(segment_two).to_have_value("")
    segment_one.fill("Oak gate measurement 950mm")
    segment_two.fill("Installed by the hall door.")
    panel.get_by_role("button", name="Propose Attachment-Safe Edit").click()
    expect(
        page.get_by_text(
            "Prepared Apple Notes attachment-safe edit proposal. Review it in "
            "Pending Approvals."
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )

    open_tab(page, "Pending Approvals")
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(
        approvals.get_by_text("Edit Apple Note Text (Attachments Fixed)")
    ).to_be_visible(timeout=20_000)
    expect(
        approvals.get_by_text("Apple Notes / iCloud · /Notes / Photo Note", exact=True)
    ).to_be_visible()
    expect(
        approvals.get_by_text(
            "Attachments unchanged and fixed in position (1): [Image: gate.png]",
            exact=True,
        )
    ).to_be_visible()
    expect(approvals).not_to_contain_text("AAAA")
    expect(approvals).not_to_contain_text("data:image")
    approvals.get_by_role("button", name="Approve Apple Notes Change").click()
    _wait_until(
        lambda: any(
            note["id"] == "x-coredata://fake/ICNote/photo-note"
            and "Oak gate measurement 950mm" in note["body_html"]
            and "Installed by the hall door." in note["body_html"]
            and '<img src="data:image/png;base64,AAAA">' in note["body_html"]
            for note in _read_notes_state(stack)["notes"]
        ),
        message="approved attachment-safe Apple Note edit updated fake Notes state",
    )
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    photo = next(
        note
        for note in _read_notes_state(stack)["notes"]
        if note["id"] == "x-coredata://fake/ICNote/photo-note"
    )
    assert photo["attachments"] == [{"name": "gate.png", "id": "att-1"}]
    assert photo["body_html"].count("<img") == 1
    assert photo["body_html"].index("<img") < photo["body_html"].index(
        "Installed by the hall door."
    )

    snapshots_dir = stack.data_dir / "note_snapshots"
    snapshots = list(snapshots_dir.glob("*.json"))
    assert len(snapshots) == 1
    assert (snapshots[0].stat().st_mode & 0o777) == 0o600
    snapshot = json.loads(snapshots[0].read_text(encoding="utf-8"))
    assert snapshot["raw_body_html"].count('<img src="data:image/png;base64,AAAA">') == 1
    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        status = conn.execute(
            "SELECT status FROM approval_requests WHERE action_type = 'note_update'"
        ).fetchone()[0]
    assert status == "executed"


def test_notes_chat_scope_phrase_routing_citations_and_notes_warning(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    _refresh_notes(page)

    open_tab(page, "Local AI Chat")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(chat_panel.get_by_text("Search scope")).to_be_visible(timeout=20_000)
    # Default scope is Projects: no project hits offers Notes without reading it.
    send_chat(page, "What is the gate measurement?")
    expect(
        chat_panel.get_by_text(
            "No matching project notes were found. If you want, I can check Apple Notes",
            exact=False,
        )
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text("Apple Notes sources retrieved for latest answer")
    ).to_have_count(0)

    # Deterministic phrase switches a Projects default turn to Notes and cites.
    send_chat(page, "In my notes, what insulation for the garden?")
    expect(
        chat_panel.get_by_text(
            "Use sheep wool insulation for the garden. "
            "[Source: Apple Notes / iCloud · /Notes / Garden Plans]"
        )
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text("Apple Notes sources retrieved for latest answer")
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.locator("li").filter(
            has_text="Apple Notes / iCloud · /Notes / Garden Plans"
        )
    ).to_be_visible()

    # Explicit Notes selector searches the mirror and flags attachment notes.
    scope_radio = page.locator('[data-testid="stRadio"]').filter(
        has_text="Search scope"
    )
    scope_radio.locator("label").filter(
        has_text=re.compile(r"^Notes$")
    ).click()
    expect(scope_radio.locator('input[type="radio"]').nth(1)).to_be_checked(
        timeout=10_000
    )
    send_chat(page, "What gate measurements were in my notes?")
    expect(
        chat_panel.locator("li").filter(
            has_text="Apple Notes / iCloud · /Notes / Photo Note"
        )
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.locator("li").filter(has_text="has attachments")
    ).to_be_visible()

    # If the mirror is stale and Notes refresh fails, chat warns but still answers.
    state = _read_notes_state(stack)
    state["error_tool"] = "export_notes"
    state["error_message"] = "Not authorized to send Apple events to Notes."
    _write_notes_state(stack, state)
    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        conn.execute(
            "UPDATE notes_sync_state SET last_sync_at = ? WHERE id = 1",
            ("1970-01-01T00:00:00+00:00",),
        )
    send_chat(page, "In my notes, what insulation for the garden?")
    expect(
        chat_panel.get_by_text("Apple Notes warning:", exact=False)
    ).to_be_visible(timeout=30_000)
    expect(
        chat_panel.get_by_text("Refreshing in the background", exact=False)
    ).to_be_visible()

    def _background_error_recorded() -> bool:
        with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
            row = conn.execute(
                "SELECT last_error FROM notes_sync_state WHERE id = 1"
            ).fetchone()
        return bool(row and "Not authorized" in str(row[0] or ""))

    _wait_until(
        _background_error_recorded,
        message="background Notes refresh failure recorded",
    )
    # Notes tab surfaces the connection error and backend stays healthy.
    open_tab(page, "Apple Notes")
    expect(
        _notes_panel(page).get_by_text("Apple Notes connection error:", exact=False)
    ).to_be_visible(timeout=20_000)
    expect(
        _notes_panel(page).get_by_text("Not authorized", exact=False)
    ).to_be_visible()


def test_chat_note_proposal_approval_and_folder_visibility(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    state = _read_notes_state(stack)
    if not any(folder.get("name") == "Home Projects" for folder in state["folders"]):
        from tests.fake_notes_mcp import make_folder

        state["folders"].append(
            make_folder(
                "iCloud",
                "Home Projects",
                folder_id="folder-home",
                account_id="acct-icloud",
            )
        )
        _write_notes_state(stack, state)
    _refresh_notes(page)

    open_tab(page, "Local AI Chat")
    send_chat(
        page,
        "SAVE_APPLE_NOTE_HOME Add this to Mac Notes under Home Projects",
    )
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text(
            "Prepared an Apple Note proposal for review.", exact=False
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )
    assert not any(
        note["title"] == "Under Stairs Shoe Rack"
        for note in _read_notes_state(stack)["notes"]
    )

    open_tab(page, "Pending Approvals")
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(approvals.get_by_text("Create Apple Note")).to_be_visible(
        timeout=20_000
    )
    expect(
        approvals.get_by_text(
            "Apple Notes / iCloud · /Home Projects / Under Stairs Shoe Rack",
            exact=True,
        )
    ).to_be_visible()
    approvals.get_by_role("button", name="Approve Apple Notes Change").click()
    _wait_until(
        lambda: any(
            note["title"] == "Under Stairs Shoe Rack"
            and note.get("folder_id") == "folder-home"
            for note in _read_notes_state(stack)["notes"]
        ),
        message="approved chat Apple Note created in Home Projects",
    )
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )

    _refresh_notes(page)
    panel = _notes_panel(page)
    expect(
        panel.get_by_role("button", name="Home Projects (1)", exact=True)
    ).to_be_visible(timeout=20_000)
    panel.get_by_role("button", name="Home Projects (1)", exact=True).click()
    expect(
        panel.get_by_role(
            "button", name=re.compile(r"^Under Stairs Shoe Rack · \x2fHome Projects")
        )
    ).to_be_visible(timeout=20_000)
