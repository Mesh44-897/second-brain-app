import json
import re
import sqlite3
import time

from PIL import Image
from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    TEST_PASSWORD,
    TEST_USER,
    create_project,
    login,
    logout,
    open_tab,
    select_file,
    select_project,
    select_saved_thread,
    send_chat,
    setup_account,
    wait_for_file,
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


def test_project_images_url_import_markdown_vision_chat_and_trash(
    page, stack, tmp_path
) -> None:
    setup_account(page, stack.frontend_url)
    create_project(
        page,
        "Garden Gate",
        "2026/garden-gate",
        starter_files=["README.md", "decisions.md"],
    )
    project_dir = stack.data_dir / "projects" / "2026" / "garden-gate"
    attachments_dir = project_dir / "attachments"
    readme = project_dir / "README.md"

    source_image = tmp_path / "gate.png"
    Image.new("RGB", (120, 80), (54, 108, 92)).save(source_image, format="PNG")

    # 1. Upload a local image from the Files & Editor image section.
    open_tab(page, "Files & Editor")
    select_file(page, r"^README\.md$")
    _open_expander(page, "Upload Image from This Mac")
    page.locator('input[type="file"]').set_input_files(str(source_image))
    expect(page.get_by_text("gate.png")).to_be_visible(timeout=15_000)
    page.get_by_label("Upload caption (optional)").fill("Oak gate photo")
    page.get_by_role("button", name="Save Uploaded Image").click()

    _wait_until(
        lambda: attachments_dir.is_dir()
        and any(attachments_dir.glob("gate-*.png")),
        message="uploaded image saved to project attachments",
    )
    uploaded_path = next(attachments_dir.glob("gate-*.png"))
    uploaded_name = uploaded_path.name
    expect(
        page.get_by_role("status").filter(has_text="Saved image").filter(
            has_text=uploaded_name
        ).first
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_text("Oak gate photo").first).to_be_visible(timeout=20_000)

    # 2. A private URL is blocked with a clear warning and no file saved.
    _open_expander(page, "Save Image from a Public URL")
    url_input = page.get_by_label("Public Image URL (http/https)")
    url_input.fill("http://127.0.0.1:8000/health")
    page.get_by_role("button", name="Download & Save Image").click()
    expect(page.get_by_text(re.compile("local/private"))).to_be_visible(timeout=20_000)

    # 3. Import a synthetic public URL (stubbed offline by the E2E backend).
    _open_expander(page, "Save Image from a Public URL")
    page.get_by_label("Public Image URL (http/https)").fill(
        "https://example.test/images/wooden-latch.png"
    )
    page.get_by_label("URL caption (optional)").fill("Latch from URL")
    page.get_by_role("button", name="Download & Save Image").click()
    _wait_until(
        lambda: any(attachments_dir.glob("wooden-latch-*.png")),
        message="URL image saved to project attachments",
    )
    url_path = next(attachments_dir.glob("wooden-latch-*.png"))
    url_name = url_path.name
    expect(page.get_by_text("Latch from URL").first).to_be_visible(timeout=20_000)
    expect(
        page.get_by_text("Source URL: https://example.test/images/wooden-latch.png")
    ).to_be_visible(timeout=20_000)
    metadata = json.loads((attachments_dir / ".metadata.json").read_text(encoding="utf-8"))
    assert metadata["items"][url_name]["caption"] == "Latch from URL"
    assert (
        metadata["items"][url_name]["source_url"]
        == "https://example.test/images/wooden-latch.png"
    )

    # 4. Insert the uploaded image into the open Markdown note and save it.
    page.get_by_role(
        "button", name=f"Insert Markdown in Current Note ({uploaded_name})"
    ).click()
    editor = page.locator('textarea[aria-label="File content"]:visible')
    expected_markdown = f"![Oak gate photo](attachments/{uploaded_name})"
    expect(editor).to_have_value(re.compile(re.escape(expected_markdown)), timeout=20_000)
    page.get_by_role("button", name="Save Changes").click()
    wait_for_file(readme, contains=expected_markdown)
    expect(page.locator('img[alt="Oak gate photo"]:visible').first).to_be_visible(timeout=20_000)

    # 5. Send the URL image to vision chat from the gallery action.
    page.get_by_role(
        "button", name=f"Ask in Chat About Image ({url_name})"
    ).click()
    open_tab(page, "Local AI Chat")
    expect(
        page.get_by_role(
            "combobox", name="Choose image(s) to send with the next message"
        )
    ).to_be_visible(timeout=20_000)
    expect(page.locator('img[alt="Latch from URL"]:visible').first).to_be_visible(
        timeout=20_000
    )
    vision_prompt = "Describe the wooden latch image"
    send_chat(page, vision_prompt)
    expect(
        page.get_by_text(
            re.compile(r"Vision test reply: analyzed 1 image\(s\) \(\d+ bytes\)\.")
        ).first
    ).to_be_visible(timeout=20_000)
    expect(
        page.get_by_role("group", name="Chat message from user").locator(
            'img[alt="Latch from URL"]'
        )
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_text("Model: e2e-vision-model").first).to_be_visible(
        timeout=20_000
    )

    with sqlite3.connect(stack.data_dir / "second_brain.db") as conn:
        row = conn.execute(
            "SELECT role, model, attachments_json FROM messages "
            "WHERE role = 'user' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert url_name in (row[2] or "")
        assistant = conn.execute(
            "SELECT model FROM messages WHERE role = 'assistant' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert assistant == ("e2e-vision-model",)

    # 6. Trash and restore the attachment through the UI; caption metadata survives.
    open_tab(page, "Files & Editor")
    _open_expander(page, f"Move {url_name} to Recoverable Trash")
    page.locator('input[aria-label="Confirm image filename"]:visible').fill(url_name)
    page.locator('button:has-text("Move Attachment to Trash"):visible').click()
    _wait_until(lambda: not url_path.exists(), message="attachment moved to trash")
    trash_dirs = [p for p in (stack.data_dir / "trash").iterdir() if p.is_dir()]
    assert len(trash_dirs) == 1
    trash_id = trash_dirs[0].name
    expect(
        page.get_by_role("status").filter(has_text="Moved image").filter(
            has_text=url_name
        ).first
    ).to_be_visible(timeout=20_000)

    open_tab(page, "Recoverable Trash")
    expect(page.get_by_text(f"ID: {trash_id}")).to_be_visible(timeout=20_000)
    page.get_by_label("Trash ID to restore").fill(trash_id)
    page.get_by_role("button", name="Restore File").click()
    _wait_until(lambda: url_path.exists(), message="attachment restored from trash")
    expect(page.get_by_text(f"ID: {trash_id}")).to_have_count(0, timeout=20_000)
    restored_metadata = json.loads(
        (attachments_dir / ".metadata.json").read_text(encoding="utf-8")
    )
    assert restored_metadata["items"][url_name]["caption"] == "Latch from URL"
    assert (
        restored_metadata["items"][url_name]["source_url"]
        == "https://example.test/images/wooden-latch.png"
    )

    # 7. Reload the saved conversation after login; the image thumbnail is shown
    # and earlier image context is still sent to the local model on follow-up.
    logout(page)
    login(page, stack.frontend_url)
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)
    select_project(page, "Garden Gate", "2026/garden-gate")
    select_saved_thread(page, vision_prompt)
    open_tab(page, "Local AI Chat")
    expect(page.get_by_text(vision_prompt, exact=True)).to_be_visible(timeout=20_000)
    expect(page.locator('img[alt="Latch from URL"]:visible').first).to_be_visible(
        timeout=20_000
    )
    expect(page.get_by_text("Model: e2e-vision-model").first).to_be_visible(
        timeout=20_000
    )
    followup_prompt = "Tell me more about the latch"
    send_chat(page, followup_prompt)
    expect(
        page.get_by_text(re.compile(r"Vision test reply: analyzed 1 image\(s\)"))
        .last
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_text("Model: e2e-test-model").first).to_be_visible(
        timeout=20_000
    )
