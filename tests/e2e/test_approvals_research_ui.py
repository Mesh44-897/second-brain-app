import json
import re
import sqlite3
import time

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_project,
    open_tab,
    select_project,
    send_chat,
    setup_account,
)


def _wait_until(condition, timeout: float = 10.0, message: str = "condition") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {message}")


def _approvals_panel(page):
    return page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))


def test_file_proposal_approve_reject_and_cross_project_target(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")
    create_project(page, "Shelly Lighting Relay", "2026/shelly-lighting-relay")
    select_project(page, "Garden Studio", "2026/garden-studio")

    garden_readme = stack.data_dir / "projects" / "2026" / "garden-studio" / "README.md"
    shelly_readme = stack.data_dir / "projects" / "2026" / "shelly-lighting-relay" / "README.md"
    original_shelly = shelly_readme.read_text(encoding="utf-8")

    # Proposal to the active project: approve writes atomically to disk.
    send_chat(page, "SAVE_GARDEN_NOTE")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text("Prepared a note for the active Garden project.")
    ).to_be_visible(timeout=20_000)

    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(
        approvals.get_by_text(
            "projects/2026/garden-studio/decisions.md"
        )
    ).to_be_visible(timeout=20_000)
    expect(approvals.get_by_text("Decision: use sheep wool insulation.")).to_be_visible()

    decisions = stack.data_dir / "projects" / "2026" / "garden-studio" / "decisions.md"
    assert not decisions.exists()
    approvals.get_by_role("button", name="Approve & Write").click()
    _wait_until(
        lambda: decisions.is_file()
        and "Decision: use sheep wool insulation." in decisions.read_text(encoding="utf-8"),
        message="approved proposal written to decisions.md",
    )
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    expect(_approvals_panel(page).get_by_text("No pending file updates.")).to_be_visible(
        timeout=20_000
    )

    # Proposal explicitly targeting a non-active project: reject must not write.
    open_tab(page, "Local AI Chat")
    send_chat(page, "SAVE_SHELLY_NOTE")
    expect(
        chat_panel.get_by_text("Prepared a note for the Shelly project.")
    ).to_be_visible(timeout=20_000)

    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(
        approvals.get_by_text("projects/2026/shelly-lighting-relay/README.md")
    ).to_be_visible(timeout=20_000)
    approvals.get_by_role("button", name="Reject").click()
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    expect(_approvals_panel(page).get_by_text("No pending file updates.")).to_be_visible(
        timeout=20_000
    )
    assert shelly_readme.read_text(encoding="utf-8") == original_shelly

    # The rejected proposal stays rejected in SQLite and a replay is impossible.
    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM approval_requests WHERE action_type = 'file_write'"
            ).fetchall()
        ]
    assert sorted(statuses) == ["executed", "rejected"]


def test_public_research_cancel_sanitization_failure_and_summary(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    # Trigger a research proposal with a clean structured query and approve it.
    send_chat(page, "PUBLIC_SEARCH_RATE")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text("I need a live public search for that.")
    ).to_be_visible(timeout=20_000)

    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(approvals.get_by_text("UK interest rate current")).to_be_visible(timeout=20_000)
    approvals.get_by_role("button", name="Send Public Search").click()
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    # Sending a search must keep the user on the approvals tab.
    expect(approvals).to_be_visible()
    expect(
        approvals.get_by_text("Approved Public Results for:").first
    ).to_be_visible(timeout=20_000)
    result_link = approvals.get_by_role(
        "link", name="Example result for UK interest rate current"
    )
    expect(result_link).to_be_visible()
    expect(result_link).to_have_attribute("href", "https://example.test/public-result-1")

    approvals.get_by_role("button", name="Summarize with Local AI in Active Chat").click()
    # Summarizing switches to chat and renders the new messages immediately.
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

    # A generic "cannot browse" reply goes through query distillation; the raw
    # private prompt must not be queued.
    private_prompt = "CANNOT_BROWSE my private balance 12345"
    send_chat(page, private_prompt)
    expect(
        chat_panel.get_by_text("I cannot browse live data, so I cannot answer that directly.")
    ).to_be_visible(timeout=20_000)

    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(approvals.get_by_text("current public information")).to_be_visible(
        timeout=20_000
    )
    expect(approvals).not_to_contain_text("12345")
    approvals.get_by_role("button", name="Cancel").click()
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(approvals.get_by_text("No pending public web searches.")).to_be_visible(
        timeout=20_000
    )

    # Manual queue + cancel flow.
    manual_input = page.get_by_label(
        "Queue a generic public search query (no private notes)"
    )
    manual_input.fill("timber suppliers Coventry UK")
    page.get_by_role("button", name="Queue for Approval").click()
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(approvals.get_by_text("timber suppliers Coventry UK")).to_be_visible(
        timeout=20_000
    )
    approvals.get_by_role("button", name="Cancel").click()
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(approvals.get_by_text("No pending public web searches.")).to_be_visible(
        timeout=20_000
    )

    # If sanitizer generation fails, nothing is queued and the raw prompt is
    # never persisted as a web-search request.
    open_tab(page, "Local AI Chat")
    send_chat(page, "SANITIZER_FAIL my private balance 98765")
    expect(
        chat_panel.get_by_text(
            "I could not prepare a privacy-safe public search query", exact=False
        )
    ).to_be_visible(timeout=20_000)

    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    open_tab(page, "Pending Approvals")
    approvals = _approvals_panel(page)
    expect(approvals.get_by_text("No pending public web searches.")).to_be_visible(
        timeout=20_000
    )
    expect(approvals).not_to_contain_text("98765")

    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        research_rows = conn.execute(
            "SELECT status, target_path FROM approval_requests "
            "WHERE action_type = 'public_research'"
        ).fetchall()
        log_rows = conn.execute(
            "SELECT query, results_json FROM research_logs"
        ).fetchall()

    serialized = " ".join(f"{status} {spec}" for status, spec in research_rows)
    assert "12345" not in serialized
    assert "98765" not in serialized
    assert {
        "UK interest rate current",
        "current public information",
        "timber suppliers Coventry UK",
    }.issubset({json.loads(spec)["query"] for _, spec in research_rows})
    assert sorted(status for status, _ in research_rows) == [
        "executed",
        "rejected",
        "rejected",
    ]
    assert len(log_rows) == 1
    assert log_rows[0][0] == "UK interest rate current"
    assert "Example result for UK interest rate current" in log_rows[0][1]


def test_ollama_failure_shows_clear_error_without_assistant_reply(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    send_chat(page, "TRIGGER_OLLAMA_500")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text(re.compile("Local Ollama service error"))
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_role("group", name="Chat message from assistant")
    ).to_have_count(0)
