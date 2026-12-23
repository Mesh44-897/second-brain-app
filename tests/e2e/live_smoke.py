"""Manual live smoke test using real Ollama (model from config.env) and DuckDuckGo.

This script is intentionally not named test_* so regular pytest runs stay
fast, deterministic and offline. Run it manually from the repository root:

    .venv/bin/python tests/e2e/live_smoke.py

It starts an isolated backend + Streamlit stack on dynamic loopback ports
using temporary data directories. It never reads or writes the user's real
projects, database, auth file, Qdrant store or trash.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e.ui_helpers import (  # noqa: E402
    create_brain_dump,
    create_project,
    open_tab,
    send_chat,
    setup_account,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_http(url: str, timeout: float, process: subprocess.Popen, log_path: Path) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        if process.poll() is not None:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
            raise RuntimeError(f"Process exited before {url} became ready.\n{tail}")
        try:
            with opener.open(url, timeout=2) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for {url}")


def _stop(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="sb-live-smoke-") as tmp:
        tmp_path = Path(tmp)
        data_dir = tmp_path / "data"
        data_dir.mkdir()

        backend_port = _free_port()
        frontend_port = _free_port()
        backend_log_path = tmp_path / "backend.log"
        frontend_log_path = tmp_path / "frontend.log"
        backend_log = backend_log_path.open("w", encoding="utf-8")
        frontend_log = frontend_log_path.open("w", encoding="utf-8")

        backend_env = os.environ.copy()
        backend_env.update(
            {
                "SB_AUTH_FILE": str(data_dir / "auth.json"),
                "SB_DB_PATH": str(data_dir / "second_brain.db"),
                "SB_PROJECTS_ROOT": str(data_dir / "projects"),
                "SB_TRASH_ROOT": str(data_dir / "trash"),
                "SB_QDRANT_PATH": str(data_dir / "qdrant_storage"),
                "OLLAMA_BASE_URL": "http://127.0.0.1:11434",
                "PYTHONUNBUFFERED": "1",
            }
        )
        frontend_env = os.environ.copy()
        frontend_env.update(
            {
                "SB_API_BASE": f"http://127.0.0.1:{backend_port}",
                "PYTHONUNBUFFERED": "1",
            }
        )

        backend = None
        frontend = None
        try:
            backend = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "backend.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(backend_port),
                ],
                cwd=ROOT,
                env=backend_env,
                stdout=backend_log,
                stderr=subprocess.STDOUT,
            )
            _wait_for_http(
                f"http://127.0.0.1:{backend_port}/health",
                timeout=30,
                process=backend,
                log_path=backend_log_path,
            )

            frontend = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "streamlit",
                    "run",
                    "frontend/app.py",
                    "--server.address=127.0.0.1",
                    "--server.port",
                    str(frontend_port),
                    "--server.headless=true",
                    "--server.fileWatcherType=none",
                    "--browser.gatherUsageStats=false",
                ],
                cwd=ROOT,
                env=frontend_env,
                stdout=frontend_log,
                stderr=subprocess.STDOUT,
            )
            _wait_for_http(
                f"http://127.0.0.1:{frontend_port}/_stcore/health",
                timeout=45,
                process=frontend,
                log_path=frontend_log_path,
            )

            frontend_url = f"http://127.0.0.1:{frontend_port}"
            result: dict = {"checks": []}
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1500, "height": 1100})
                page = context.new_page()
                page.set_default_timeout(20_000)
                page.set_default_navigation_timeout(30_000)

                setup_account(page, frontend_url)
                create_project(page, "Live Smoke", "2026/live-smoke")

                body = (
                    "LiveSmokeMarker8217: greenhouse door planning.\n\n"
                    "The greenhouse door needs a 900mm brass hinge.\n\n"
                    + ("Extra rough notes about timber shelves, paint and glazing. " * 12)
                )
                create_brain_dump(page, "Greenhouse hinge dump", body)
                dump_files = list(
                    (data_dir / "projects" / "2026" / "live-smoke" / "brain-dumps").glob(
                        "*.md"
                    )
                )
                assert len(dump_files) == 1, dump_files
                assert "900mm brass hinge" in dump_files[0].read_text(encoding="utf-8")
                result["checks"].append("brain_dump_saved_to_timestamped_markdown")

                chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
                send_chat(
                    page,
                    "What hinge size does LiveSmokeMarker8217 need in the greenhouse project?",
                )
                assistant_messages = chat_panel.get_by_role(
                    "group", name="Chat message from assistant"
                )
                expect(assistant_messages).to_have_count(1, timeout=180_000)
                first_reply = assistant_messages.last.inner_text()
                assert "900" in first_reply, first_reply
                expect(
                    chat_panel.get_by_text("Sources retrieved for latest answer")
                ).to_be_visible(timeout=20_000)
                expect(
                    chat_panel.get_by_text(
                        re.compile(
                            r"projects/2026/live-smoke/brain-dumps/.*greenhouse-hinge-dump\.md"
                        )
                    ).first
                ).to_be_visible(timeout=20_000)
                result["checks"].append("real_qwen_chat_cited_brain_dump")
                result["first_reply_preview"] = first_reply[:300]

                # Ask a private question that needs current public data. Either
                # the RESEARCH block path or the cannot-browse distillation path
                # must produce a generic query with no private balance/name.
                send_chat(
                    page,
                    "My savings account has £12,345.67 - what is the current UK interest rate?",
                )
                expect(assistant_messages).to_have_count(2, timeout=180_000)
                expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
                    timeout=20_000
                )
                open_tab(page, "Pending Approvals")
                approvals = page.get_by_role(
                    "tabpanel", name=re.compile("^Pending Approvals")
                )
                approvals_text = approvals.inner_text()
                assert "12,345.67" not in approvals_text, approvals_text
                assert "savings account" not in approvals_text.lower(), approvals_text
                assert "Exact Outgoing Query" in approvals_text, approvals_text
                result["checks"].append("live_public_query_sanitized")
                result["sanitized_query_panel"] = approvals_text[:300]

                approvals.get_by_role("button", name="Cancel").click()
                expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
                    timeout=20_000
                )

                # One explicit live DuckDuckGo query after manual approval.
                open_tab(page, "Pending Approvals")
                approvals = page.get_by_role(
                    "tabpanel", name=re.compile("^Pending Approvals")
                )
                approvals.get_by_label(
                    "Queue a generic public search query (no private notes)"
                ).fill("Bank of England base rate today")
                page.get_by_role("button", name="Queue for Approval").click()
                expect(page.get_by_role("tab", name="Pending Approvals (1)")).to_be_visible(
                    timeout=20_000
                )
                open_tab(page, "Pending Approvals")
                approvals = page.get_by_role(
                    "tabpanel", name=re.compile("^Pending Approvals")
                )
                expect(approvals.get_by_text("Bank of England base rate today")).to_be_visible(
                    timeout=20_000
                )
                approvals.get_by_role("button", name="Send Public Search").click()
                expect(page.get_by_role("tab", name="Pending Approvals (0)")).to_be_visible(
                    timeout=90_000
                )
                # Sending the search must leave the user on Pending Approvals.
                expect(approvals).to_be_visible(timeout=20_000)
                expect(
                    approvals.get_by_text("Approved Public Results for:")
                ).to_be_visible(timeout=20_000)
                links = approvals.get_by_role("link")
                assert links.count() >= 1, approvals.inner_text()
                result["checks"].append("live_duckduckgo_search_approved")
                result["public_results_preview"] = approvals.inner_text()[:500]

                # Summarizing must switch to chat and show the new summary
                # immediately without a manual rerun.
                approvals.get_by_role(
                    "button", name="Summarize with Local AI in Active Chat"
                ).click()
                expect(
                    page.get_by_text("Summary added to Local AI Chat tab!")
                ).to_be_visible(timeout=180_000)
                chat_panel = page.get_by_role("tabpanel", name="Local AI Chat")
                expect(chat_panel).to_be_visible(timeout=20_000)
                expect(
                    chat_panel.get_by_text(
                        "Using these untrusted public search results", exact=False
                    ).first
                ).to_be_visible(timeout=20_000)
                expect(
                    chat_panel.get_by_role(
                        "group", name="Chat message from assistant"
                    )
                ).to_have_count(3, timeout=180_000)
                result["checks"].append("live_summary_visible_in_chat")

                browser.close()

            print(json.dumps(result, indent=2))
        finally:
            _stop(frontend)
            _stop(backend)
            backend_log.close()
            frontend_log.close()


if __name__ == "__main__":
    main()
