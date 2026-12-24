import time
from pathlib import Path

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    TEST_PASSWORD,
    TEST_USER,
    create_project,
    login,
    logout,
    open_tab,
    save_current_file,
    setup_account,
)


def _wait_for_file(path: Path, expected: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.is_file() and path.read_text(encoding="utf-8") == expected:
            return
        time.sleep(0.2)
    actual = path.read_text(encoding="utf-8") if path.is_file() else "<missing>"
    raise AssertionError(f"File {path} did not contain expected content. Actual: {actual!r}")


def test_auth_setup_logout_wrong_password_login_and_restart(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    logout(page)

    page.get_by_label("Username").fill(TEST_USER)
    for bad_password in ("bad", "wrong-password"):
        page.get_by_label("Password", exact=True).fill(bad_password)
        page.get_by_role("button", name="Log In").click()
        expect(page.get_by_text("Invalid username or password.")).to_be_visible()
        expect(page.get_by_text("JSONDecodeError")).to_have_count(0)

    page.get_by_label("Password", exact=True).fill(TEST_PASSWORD)
    page.get_by_role("button", name="Log In").click()
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)

    # Session tokens are in-memory; after a backend restart the next rerun
    # must return the browser to the login screen.
    stack.restart_backend()
    page.get_by_role("button", name="+ New Conversation").click()
    expect(page.get_by_text("Sign In")).to_be_visible(timeout=20_000)

    login(page, stack.frontend_url)
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)


def test_editor_save_stale_conflict_trash_and_restore(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    readme = stack.data_dir / "projects" / "2026" / "garden-studio" / "README.md"
    assert readme.is_file()
    expect(page.get_by_label("File content")).to_have_value(
        "# Garden Studio\n\nProject notes.\n"
    )

    updated = "# Garden Studio\n\nUpdated notes with lavender paint.\n"
    save_current_file(page, updated)
    _wait_for_file(readme, updated)
    expect(
        page.get_by_role("tabpanel", name="Files & Editor")
        .get_by_text("Updated notes with lavender paint.", exact=True)
        .last
    ).to_be_visible()

    # External change after load must never be silently overwritten.
    # Streamlit reloads the changed file (new SHA-keyed editor) before the
    # stale save can land; the API-level 409 guard is covered by pytest unit tests.
    external = "# Garden Studio\n\nChanged on disk by another editor.\n"
    readme.write_text(external, encoding="utf-8")
    save_current_file(page, "# Garden Studio\n\nStale overwrite attempt.\n")
    editor = page.locator('textarea[aria-label="File content"]:visible')
    expect(editor).to_have_count(1, timeout=10_000)
    expect(editor).to_have_value(external)
    assert readme.read_text(encoding="utf-8") == external

    page.get_by_text("Move File to Recoverable Trash", exact=True).click()
    confirm_input = page.get_by_label("Confirm filename")
    confirm_input.fill("wrong-name.md")
    page.get_by_role("button", name="Move to Trash").click()
    expect(page.get_by_text("Confirmation mismatch")).to_be_visible()

    confirm_input.fill("README.md")
    page.get_by_role("button", name="Move to Trash").click()
    expect(
        page.get_by_text("This project folder currently has no active files.")
    ).to_be_visible(timeout=20_000)
    assert not readme.exists()

    trash_dirs = [p for p in (stack.data_dir / "trash").iterdir() if p.is_dir()]
    assert len(trash_dirs) == 1
    trash_id = trash_dirs[0].name

    open_tab(page, "Recoverable Trash")
    expect(page.get_by_text(f"ID: {trash_id}")).to_be_visible()
    page.get_by_label("Trash ID to restore").fill(trash_id)
    page.get_by_role("button", name="Restore File").click()
    _wait_for_file(readme, external)
    expect(
        page.get_by_role("tabpanel", name="Recoverable Trash").get_by_text(
            f"ID: {trash_id}"
        )
    ).to_have_count(0)


def test_brain_dump_empty_body_validation(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")
    open_tab(page, "Brain Dump")
    page.get_by_role("button", name="Save Brain Dump").click()
    expect(page.get_by_text("Write something before saving your brain dump.")).to_be_visible()
