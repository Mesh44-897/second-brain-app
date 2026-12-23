import re

from playwright.sync_api import expect

from tests.e2e.ui_helpers import (
    create_project,
    open_tab,
    send_chat,
    setup_account,
)


def _tab_style(tab) -> dict:
    return tab.evaluate(
        """el => {
            const p = el.querySelector('p');
            const cs = getComputedStyle(el);
            const ps = p ? getComputedStyle(p) : cs;
            return {
                background: cs.backgroundColor,
                color: ps.color,
                weight: ps.fontWeight,
            };
        }"""
    )


def test_sticky_tabs_scroll_reset_and_pending_approval_highlight(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    send_chat(page, "SAVE_GARDEN_NOTE")
    chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
    expect(
        chat_panel.get_by_text("Prepared a note for the active Garden project.")
    ).to_be_visible(timeout=20_000)
    expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible()

    pending_tab = page.get_by_role("tab", name="Pending Approvals (1)")
    pending_style = _tab_style(pending_tab)
    assert pending_style["background"] != "rgba(0, 0, 0, 0)"
    assert pending_style["color"] == "rgb(180, 83, 9)"
    assert int(pending_style["weight"]) >= 700

    tablist_style = page.locator(
        '[data-testid="stTabs"] [role="tablist"]'
    ).evaluate(
        """el => {
            const cs = getComputedStyle(el);
            return {position: cs.position, background: cs.backgroundColor, top: cs.top};
        }"""
    )
    assert tablist_style["position"] == "sticky"
    assert tablist_style["background"] != "rgba(0, 0, 0, 0)"
    assert tablist_style["top"] == "60px"

    # Make the Files & Editor tab tall enough to scroll well below the fold.
    readme = stack.data_dir / "projects" / "2026" / "garden-studio" / "README.md"
    readme.write_text(
        "# Garden Studio\n\n"
        + "\n\n".join(f"Long preview paragraph {i}." for i in range(90))
        + "\n",
        encoding="utf-8",
    )
    open_tab(page, "Files & Editor")
    main = page.locator('[data-testid="stMain"]')
    page.wait_for_function(
        """() => {
            const el = document.querySelector('[data-testid="stMain"]');
            return el && el.scrollHeight > el.clientHeight + 400;
        }""",
        timeout=20_000,
    )
    main.evaluate("el => el.scrollTo(0, el.scrollHeight)")
    page.wait_for_function(
        """() => document.querySelector('[data-testid="stMain"]').scrollTop > 100"""
    )

    stuck_tab = page.get_by_role("tab", name="Pending Approvals (1)")
    box = stuck_tab.bounding_box()
    assert box is not None
    assert 50 <= box["y"] <= 80
    assert box["y"] + box["height"] <= page.viewport_size["height"]
    expect(stuck_tab).to_be_visible()

    # Clicking from the bottom of the page switches tabs and resets scroll.
    stuck_tab.click()
    page.wait_for_function(
        """() => document.querySelector('[data-testid="stMain"]').scrollTop === 0""",
        timeout=10_000,
    )
    approvals = page.get_by_role("tabpanel", name=re.compile("^Pending Approvals"))
    expect(
        approvals.get_by_text("projects/2026/garden-studio/decisions.md")
    ).to_be_visible(timeout=20_000)

    # Resolving the last approval clears the highlight.
    approvals.get_by_role("button", name="Reject").click()
    expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
        timeout=20_000
    )
    page.wait_for_function(
        """() => {
            const tab = Array.from(
                document.querySelectorAll('[data-testid="stTabs"] [role="tab"]')
            ).find(el => el.textContent.includes('Pending Approvals (0)'));
            if (!tab) return false;
            return getComputedStyle(tab).backgroundColor === 'rgba(0, 0, 0, 0)';
        }""",
        timeout=10_000,
    )
    cleared_style = _tab_style(page.get_by_role("tab", name="Pending Approvals (0)"))
    assert cleared_style["color"] != "rgb(180, 83, 9)"


def test_sticky_tab_bar_uses_dark_theme_background(page, stack) -> None:
    page.emulate_media(color_scheme="dark")
    setup_account(page, stack.frontend_url)

    styles = page.evaluate(
        """() => {
            const app = document.querySelector('[data-testid="stApp"]');
            const tablist = document.querySelector(
                '[data-testid="stTabs"] [role="tablist"]'
            );
            const tabs = Array.from(
                document.querySelectorAll('[data-testid="stTabs"] [role="tab"]')
            );
            return {
                appBackground: getComputedStyle(app).backgroundColor,
                tablistBackground: getComputedStyle(tablist).backgroundColor,
                tablistPosition: getComputedStyle(tablist).position,
                tabColors: tabs.map(tab => {
                    const p = tab.querySelector('p') || tab;
                    return getComputedStyle(p).color;
                }),
            };
        }"""
    )
    assert styles["tablistPosition"] == "sticky"
    assert styles["tablistBackground"] == styles["appBackground"]
    assert styles["tablistBackground"] == "rgb(23, 22, 20)"
    assert all(color != styles["tablistBackground"] for color in styles["tabColors"])
