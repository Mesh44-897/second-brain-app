import re
import sqlite3

from playwright.sync_api import expect

from tests.e2e.ui_helpers import create_project, open_tab, setup_account


def test_backup_ui_creates_snapshot_listed_and_safe(page, stack) -> None:
    setup_account(page, stack.frontend_url)
    create_project(page, "Garden Studio", "2026/garden-studio")

    readme = stack.data_dir / "projects" / "2026" / "garden-studio" / "README.md"
    readme.write_text("# Garden Studio\n\nBackup UI marker.\n", encoding="utf-8")

    open_tab(page, "Backups")
    panel = page.get_by_role("tabpanel", name="Backups")
    expect(panel.get_by_text("Rolling Local Backups")).to_be_visible()
    expect(panel.get_by_text("No backup snapshots yet.")).to_be_visible()

    panel.get_by_role("button", name="Create Backup Snapshot").click()
    expect(
        panel.get_by_text(re.compile(r"created \(\d+ files, \d+ bytes\)"))
    ).to_be_visible(timeout=20_000)

    snapshots = sorted(p for p in stack.backup_dir.iterdir() if p.is_dir())
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    backed_readme = snapshot / "projects" / "2026" / "garden-studio" / "README.md"
    assert backed_readme.is_file()
    assert "Backup UI marker." in backed_readme.read_text(encoding="utf-8")
    db_copy = snapshot / "second-brain-data" / "second_brain.db"
    assert db_copy.is_file()
    with sqlite3.connect(db_copy) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not any(p.name == "auth.json" for p in snapshot.rglob("*"))

    expect(
        panel.get_by_text(re.compile(r"— \d+ files, \d+ bytes"))
    ).to_be_visible()
    expect(panel.get_by_text(snapshot.name, exact=True).last).to_be_visible()
