import re

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_brain_dump,
    create_project,
    open_tab,
    select_saved_thread,
    send_chat,
    setup_account,
)


def test_chat_threads_new_conversation_failure_recovery_and_reindex_skip(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")
    create_brain_dump(
        page,
        "Narwhal plan",
        "NarwhalMarker7788 lives in the garden shed next to the insulation.",
    )

    first_prompt = "Tell me about NarwhalMarker7788"
    send_chat(page, first_prompt)
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {first_prompt}")
    ).to_be_visible(timeout=20_000)
    expect(chat_panel.get_by_text("Sources retrieved for latest answer")).to_be_visible()
    expect(
        chat_panel.get_by_text(
            re.compile(r"projects/2026/garden-studio/brain-dumps/.*-narwhal-plan\.md")
        ).first
    ).to_be_visible()

    # A follow-up in the same thread receives prior conversation history.
    send_chat(page, "FOLLOWUP_CONTEXT_CHECK")
    expect(
        chat_panel.get_by_text("Earlier context retained for follow-up.")
    ).to_be_visible(timeout=20_000)

    # Starting a new conversation clears visible messages and old citations.
    page.get_by_role("button", name="+ New Conversation").click()
    open_tab(page, "Local AI Chat")
    expect(
        chat_panel.get_by_text(first_prompt, exact=True)
    ).to_have_count(0, timeout=20_000)
    expect(chat_panel.get_by_text("Sources retrieved for latest answer")).to_have_count(0)

    second_prompt = "Second thread marker"
    send_chat(page, second_prompt)
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {second_prompt}")
    ).to_be_visible(timeout=20_000)

    # Switching back to the saved thread restores only that thread's messages.
    select_saved_thread(page, first_prompt)
    open_tab(page, "Local AI Chat")
    expect(chat_panel.get_by_text(first_prompt, exact=True)).to_be_visible(
        timeout=20_000
    )
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {first_prompt}")
    ).to_be_visible()
    expect(chat_panel.get_by_text(second_prompt, exact=True)).to_have_count(0)

    # A model error is shown clearly, and the same thread can recover afterward.
    send_chat(page, "TRIGGER_OLLAMA_500")
    expect(
        chat_panel.get_by_text(re.compile("Local Ollama service error"))
    ).to_be_visible(timeout=20_000)
    recovery_prompt = "Recovery after model error"
    send_chat(page, recovery_prompt)
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {recovery_prompt}")
    ).to_be_visible(timeout=20_000)
    expect(
        chat_panel.get_by_text(f"Deterministic test reply for: {first_prompt}")
    ).to_be_visible()

    # Manual reindex reports updated files and unsupported file types.
    (stack.data_dir / "projects" / "2026" / "garden-studio" / "image.png").write_bytes(
        b"\x89PNG\r\n\x1a\n"
    )
    page.get_by_role("button", name="Reindex Search").click()
    expect(
        page.get_by_text(re.compile(r"Indexed \d+ updated files"))
    ).to_be_visible(timeout=30_000)
    expect(
        page.get_by_text("Skipped unsupported: 2026/garden-studio/image.png")
    ).to_be_visible()
