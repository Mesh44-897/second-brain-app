import re
import time

from playwright.sync_api import Page, expect

TEST_USER = "test-user"
TEST_PASSWORD = "e2e-test-password-123"


def setup_account(page: Page, frontend_url: str) -> None:
    page.goto(frontend_url, wait_until="domcontentloaded")
    expect(page.get_by_text("First-Time Setup: Create Local Account")).to_be_visible(timeout=20_000)
    page.get_by_label("Username").fill(TEST_USER)
    page.get_by_label("Password (min 8 chars)").fill(TEST_PASSWORD)
    page.get_by_role("button", name="Create Account").click()
    expect(page.get_by_text("Signed in as:")).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Brain Dump")).to_be_visible()


def login(page: Page, frontend_url: str, password: str = TEST_PASSWORD) -> None:
    page.goto(frontend_url, wait_until="domcontentloaded")
    expect(page.get_by_text("Sign In")).to_be_visible(timeout=20_000)
    page.get_by_label("Username").fill(TEST_USER)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Log In").click()


def logout(page: Page) -> None:
    page.get_by_role("button", name="Log Out").click()
    expect(page.get_by_text("Sign In")).to_be_visible(timeout=20_000)


def set_starter_files(page: Page, starter_files: list[str]) -> None:
    """Replace the project form's starter-file selection with exact options."""
    clear_all = page.get_by_role("button", name="Clear all")
    if clear_all.is_visible():
        clear_all.click()
    if not starter_files:
        return
    combobox = page.get_by_role("combobox", name="Starter files")
    for option_name in starter_files:
        option = page.locator('[role="option"]').filter(
            has_text=re.compile(f"^{re.escape(option_name)}$")
        )
        for _ in range(3):
            if option.is_visible():
                break
            combobox.click()
            page.wait_for_timeout(200)
        expect(option).to_be_visible(timeout=5_000)
        option.click()
    page.keyboard.press("Escape")
    # Move focus out of the multiselect so the next button click is not
    # swallowed while the widget commits its blur/rerun.
    page.keyboard.press("Tab")


def _wait_for_project_option(
    page: Page, display_name: str, rel_path: str, timeout: float = 6.0
) -> bool:
    combobox = page.get_by_role("combobox", name="Active Project")
    if not combobox.is_visible():
        return False
    option = page.locator('[role="option"]').filter(
        has_text=re.compile(f"{re.escape(display_name)}.*{re.escape(rel_path)}")
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            combobox.click()
            if option.first.is_visible():
                page.keyboard.press("Escape")
                return True
        except Exception:
            pass
        page.wait_for_timeout(300)
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    return False


def create_project(
    page: Page,
    display_name: str,
    rel_path: str,
    *,
    year: int | None = None,
    description: str = "",
    starter_files: list[str] | None = None,
) -> None:
    name_input = page.get_by_label("Display Name")
    for _attempt in range(3):
        if not name_input.is_visible():
            page.get_by_text("New Project", exact=True).click()
            expect(name_input).to_be_visible()
        name_input.fill(display_name)
        effective_year = year
        if effective_year is None:
            match = re.match(r"^(\d{4})/", rel_path)
            if match:
                effective_year = int(match.group(1))
        if effective_year is not None:
            page.get_by_label("Starting Year").fill(str(effective_year))
        if description:
            page.get_by_label("Description (optional)").fill(description)
        if starter_files is not None:
            set_starter_files(page, starter_files)
        # Selecting starter files triggers Streamlit reruns; wait for the
        # form to settle before clicking Create so the click is not swallowed.
        page.wait_for_timeout(800)
        page.get_by_role("button", name="Create", exact=True).click()
        page.wait_for_timeout(1000)
        if _wait_for_project_option(page, display_name, rel_path):
            break
    else:
        raise AssertionError(f"Project was not created: {rel_path}")
    select_project(page, display_name, rel_path)


def select_project(page: Page, display_name: str, rel_path: str) -> None:
    combobox = page.get_by_role("combobox", name="Active Project")
    expect(combobox).to_be_visible(timeout=20_000)
    option = page.locator('[role="option"]').filter(
        has_text=re.compile(f"{re.escape(display_name)}.*{re.escape(rel_path)}")
    )
    # A sidebar rerun can swallow the first click, so retry until the list opens.
    for _ in range(5):
        combobox.click()
        try:
            option.wait_for(state="visible", timeout=1500)
            break
        except Exception:
            page.wait_for_timeout(300)
    expect(option).to_be_visible(timeout=5_000)
    option.click()
    expect(combobox).to_have_value(re.compile(re.escape(rel_path)))


def _wait_for_streamlit_idle(page: Page, timeout: float = 20_000) -> None:
    page.wait_for_function(
        """() => {
            const app = document.querySelector('[data-testid="stApp"]');
            return !!app && app.getAttribute('data-test-script-state') === 'notRunning';
        }""",
        timeout=timeout,
    )


def open_tab(page: Page, label: str) -> None:
    tab = page.get_by_role("tab", name=re.compile(f"^{re.escape(label)}"))
    panel = page.get_by_role("tabpanel", name=re.compile(f"^{re.escape(label)}"))
    for _attempt in range(4):
        _wait_for_streamlit_idle(page)
        if tab.get_attribute("aria-selected") == "true" and panel.is_visible():
            return
        # Stateful tabs rerun the script when clicked. Observe the Streamlit
        # script-state transition so the caller does not interact mid-rerun.
        page.evaluate(
            """() => {
                window.__sbTabRerun = {sawRunning: false};
                const app = document.querySelector('[data-testid="stApp"]');
                if (!app) return;
                if (window.__sbTabObserver) window.__sbTabObserver.disconnect();
                const record = () => {
                    if (app.getAttribute('data-test-script-state') === 'running') {
                        window.__sbTabRerun.sawRunning = true;
                    }
                };
                record();
                window.__sbTabObserver = new MutationObserver(record);
                window.__sbTabObserver.observe(app, {
                    attributes: true,
                    attributeFilter: ['data-test-script-state'],
                });
            }"""
        )
        tab.click()
        try:
            page.wait_for_function(
                """() => {
                    const app = document.querySelector('[data-testid="stApp"]');
                    if (!app) return false;
                    return (
                        window.__sbTabRerun &&
                        window.__sbTabRerun.sawRunning &&
                        app.getAttribute('data-test-script-state') === 'notRunning'
                    );
                }""",
                timeout=10_000,
            )
        except Exception:
            page.wait_for_timeout(300)
            continue
        expect(tab).to_have_attribute("aria-selected", "true", timeout=5_000)
        expect(panel).to_be_visible(timeout=5_000)
        return
    raise AssertionError(f"Could not open tab: {label}")


def open_approvals(page: Page):
    open_tab(page, "Pending Approvals")
    return page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))


def expect_pending_count(page: Page, count: int, timeout: int = 20_000) -> None:
    expect(page.get_by_role("tab", name=f"Pending Approvals ({count})")).to_be_visible(
        timeout=timeout
    )


def _fill_stable(page: Page, locator, value: str, attempts: int = 5) -> None:
    """Fill a Streamlit input, retrying if an in-flight rerun clears it."""
    for _attempt in range(attempts):
        _wait_for_streamlit_idle(page)
        locator.fill(value)
        try:
            expect(locator).to_have_value(value, timeout=1_500)
        except Exception:
            page.wait_for_timeout(250)
            continue
        page.wait_for_timeout(200)
        try:
            if locator.input_value() == value:
                return
        except Exception:
            pass
        page.wait_for_timeout(250)
    raise AssertionError(f"Could not fill field stably: {value[:40]!r}")


def create_brain_dump(page: Page, title: str, content: str) -> None:
    open_tab(page, "Brain Dump")
    _wait_for_streamlit_idle(page)
    page.wait_for_timeout(200)
    if title:
        _fill_stable(page, page.get_by_label("Title (optional)"), title)
    body = page.get_by_label("Brain dump", exact=True)
    _fill_stable(page, body, content)
    page.get_by_role("button", name="Save Brain Dump").click()
    expect(page.get_by_text(re.compile(r"Saved `?brain-dumps/")).first).to_be_visible(
        timeout=20_000
    )


def send_chat(page: Page, message: str) -> None:
    open_tab(page, "Local AI Chat")
    chat_input = page.get_by_placeholder(
        "Ask across your projects or request a public search..."
    )
    send_button = page.get_by_role("button", name="Send message")
    for _attempt in range(5):
        _wait_for_streamlit_idle(page)
        try:
            chat_input.fill(message)
            expect(chat_input).to_have_value(message, timeout=2_000)
        except Exception:
            # A delayed Streamlit rerun can clear the draft input; retry.
            page.wait_for_timeout(300)
            continue
        if send_button.is_enabled():
            send_button.click()
        else:
            chat_input.press("Enter")
        try:
            expect(page.get_by_text(message, exact=True).last).to_be_visible(
                timeout=5_000
            )
            return
        except Exception:
            page.wait_for_timeout(500)
    raise AssertionError(f"Could not send chat message: {message}")


def select_file(page: Page, pattern: str) -> None:
    open_tab(page, "Files & Editor")
    file_picker = page.get_by_role("combobox", name="Select file")
    file_picker.click()
    page.locator('[role="option"]').filter(has_text=re.compile(pattern)).click()
    expect(file_picker).to_have_value(re.compile(pattern), timeout=20_000)
    expect(page.locator('textarea[aria-label="File content"]:visible')).to_be_visible(
        timeout=20_000
    )
    # Let the Streamlit rerun replace the previous editor DOM fully so strict
    # locators do not see the old and new textareas at the same time.
    _wait_for_streamlit_idle(page)
    page.wait_for_timeout(250)


def save_current_file(page: Page, content: str) -> None:
    editor = page.locator('textarea[aria-label="File content"]:visible')
    editor.fill(content)
    page.get_by_role("button", name="Save Changes").click()


def open_trash_form(page: Page):
    confirm = page.get_by_label("Confirm filename")
    if not confirm.is_visible():
        page.get_by_text("Move File to Recoverable Trash", exact=True).click()
    expect(confirm).to_be_visible(timeout=20_000)
    expect(confirm).to_be_editable(timeout=20_000)
    return confirm


def select_saved_thread(page: Page, title_prefix: str) -> None:
    combobox = page.get_by_role("combobox", name="Saved threads")
    combobox.click()
    page.locator('[role="option"]').filter(
        has_text=re.compile(re.escape(title_prefix))
    ).first.click()
    expect(combobox).to_have_value(re.compile(re.escape(title_prefix)))


def set_excluded_project(page: Page, label: str) -> None:
    open_tab(page, "Local AI Chat")
    multiselect = page.get_by_role("combobox", name="Projects to ignore in this turn")
    if not multiselect.is_visible():
        page.get_by_text("Exclude projects from cross-project search").click()
    expect(multiselect).to_be_visible()
    # The expander toggle can trigger a Streamlit rerun that detaches the
    # first click, so retry until the option list is actually open.
    option = page.locator('[role="option"]').filter(has_text=label)
    for _ in range(3):
        multiselect.click()
        try:
            option.wait_for(state="visible", timeout=1500)
            break
        except Exception:
            page.wait_for_timeout(300)
    expect(option).to_be_visible(timeout=5_000)
    option.click()
    page.keyboard.press("Escape")


def wait_for_file(path, *, expected: str | None = None, contains: str | None = None, timeout: float = 10.0) -> None:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.is_file():
            content = path.read_text(encoding="utf-8")
            if expected is not None and content == expected:
                return
            if contains is not None and contains in content:
                return
            if expected is None and contains is None:
                return
        time.sleep(0.2)
    actual = path.read_text(encoding="utf-8") if path.is_file() else "<missing>"
    raise AssertionError(
        f"File {path} did not reach expected state. Actual: {actual[:500]!r}"
    )
