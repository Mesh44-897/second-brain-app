import re
import time

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_project,
    expect_pending_count,
    open_approvals,
    open_tab,
    send_chat,
    setup_account,
)


def _approvals_panel(page):
    return page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))


def _wait_until(condition, timeout: float = 10.0, message: str = "condition") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {message}")


def test_stale_file_proposal_is_blocked_and_can_be_rejected(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(
        page,
        "Garden Studio",
        "2026/garden-studio",
        starter_files=["README.md", "decisions.md"],
    )
    decisions = (
        stack.data_dir / "projects" / "2026" / "garden-studio" / "decisions.md"
    )
    original = decisions.read_text(encoding="utf-8")

    send_chat(page, "SAVE_GARDEN_NOTE")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text("Prepared a note for the active Garden project.")
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 1)

    approvals = open_approvals(page)
    expect(
        approvals.get_by_text("projects/2026/garden-studio/decisions.md")
    ).to_be_visible(timeout=20_000)

    external = original + "\n- External edit after proposal.\n"
    decisions.write_text(external, encoding="utf-8")

    approvals.get_by_role("button", name="Approve & Write").click()
    expect(
        page.get_by_text("Target file changed on disk after this proposal was prepared")
    ).to_be_visible(timeout=20_000)
    assert decisions.read_text(encoding="utf-8") == external
    expect_pending_count(page, 1)

    approvals.get_by_role("button", name="Reject").click()
    expect_pending_count(page, 0)
    approvals = open_approvals(page)
    expect(approvals.get_by_text("No pending file updates.")).to_be_visible(
        timeout=20_000
    )
    assert decisions.read_text(encoding="utf-8") == external


def test_research_manual_validation_truncation_failure_and_multiple_pending(
    page, stack
) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    approvals = open_approvals(page)
    manual_input = page.get_by_label(
        "Queue a generic public search query (no private notes)"
    )

    # Empty manual query is rejected visibly and queues nothing.
    page.get_by_role("button", name="Queue for Approval").click()
    expect(
        page.get_by_text("Enter a public search query before queuing.")
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 0)

    # Overlong queries are normalized to a single bounded line.
    long_query = "timber suppliers " + ("x" * 200)
    expected_query = " ".join(long_query.split())[:120]
    manual_input.fill(long_query)
    page.get_by_role("button", name="Queue for Approval").click()
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    expect(approvals.get_by_text(expected_query, exact=False)).to_be_visible(
        timeout=20_000
    )
    expect(approvals.get_by_text("x" * 121)).to_have_count(0)

    # Multiple pending requests can coexist; cancelling one leaves the other.
    manual_input.fill("UK interest rate current")
    page.get_by_role("button", name="Queue for Approval").click()
    expect_pending_count(page, 2)
    approvals = open_approvals(page)
    expect(approvals.get_by_text(expected_query, exact=False)).to_be_visible(
        timeout=20_000
    )
    expect(approvals.get_by_text("UK interest rate current")).to_be_visible()

    # Newest request is rendered first; cancel the older long-query card.
    approvals.get_by_role("button", name="Cancel").nth(1).click()
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    expect(approvals.get_by_text(expected_query, exact=False)).to_have_count(0)
    expect(approvals.get_by_text("UK interest rate current")).to_be_visible()

    # A public search provider failure is shown clearly and stays retryable/cancellable.
    approvals.get_by_role("button", name="Cancel").click()
    expect_pending_count(page, 0)
    approvals = open_approvals(page)
    manual_input = page.get_by_label(
        "Queue a generic public search query (no private notes)"
    )
    manual_input.fill("TRIGGER_SEARCH_FAIL timber prices")
    page.get_by_role("button", name="Queue for Approval").click()
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    approvals.get_by_role("button", name="Send Public Search").click()
    expect(
        page.get_by_text(
            re.compile("Public search failed for approved query.*simulated DuckDuckGo outage")
        )
    ).to_be_visible(timeout=20_000)
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    expect(approvals.get_by_text("TRIGGER_SEARCH_FAIL timber prices")).to_be_visible()
    approvals.get_by_role("button", name="Cancel").click()
    expect_pending_count(page, 0)
    approvals = open_approvals(page)

    # Summary generation failure leaves the approved results and UI usable.
    manual_input = page.get_by_label(
        "Queue a generic public search query (no private notes)"
    )
    manual_input.fill("TRIGGER_SUMMARY_500 timber prices")
    page.get_by_role("button", name="Queue for Approval").click()
    expect_pending_count(page, 1)
    approvals = open_approvals(page)
    approvals.get_by_role("button", name="Send Public Search").click()
    expect_pending_count(page, 0)
    approvals = open_approvals(page)
    expect(
        approvals.get_by_text("Approved Public Results for:").first
    ).to_be_visible(timeout=20_000)
    approvals.get_by_role(
        "button", name="Summarize with Local AI in Active Chat"
    ).click()
    expect(
        page.get_by_text(re.compile("Local Ollama service error"))
    ).to_be_visible(timeout=20_000)
    expect(
        approvals.get_by_text("Approved Public Results for:").first
    ).to_be_visible()
    expect(
        approvals.get_by_role("button", name="Summarize with Local AI in Active Chat")
    ).to_be_visible()

    # The rest of the app still works after the failed summary.
    open_tab(page, "Local AI Chat")
    prompt = "Normal chat after failed summary"
    send_chat(page, prompt)
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {prompt}")
    ).to_be_visible(timeout=20_000)
