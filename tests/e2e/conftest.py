import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from tests.fake_notes_mcp import (
    make_folder,
    make_note,
    make_state,
    write_state,
)

ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = Path(__file__).resolve().parent
ARTIFACTS_DIR = E2E_DIR / "artifacts"


def _seed_fake_notes_state(state_path: Path) -> None:
    accounts = [
        {"name": "iCloud", "id": "acct-icloud"},
        {"name": "Google", "id": "acct-google"},
    ]
    folders = [
        make_folder("iCloud", "Notes", folder_id="folder-notes", account_id="acct-icloud"),
        make_folder(
            "iCloud",
            "Hall",
            folder_id="folder-hall",
            account_id="acct-icloud",
            parent_id="folder-notes",
        ),
        make_folder(
            "iCloud",
            "Empty",
            folder_id="folder-empty",
            account_id="acct-icloud",
        ),
        make_folder(
            "iCloud",
            "X% Mahesh",
            folder_id="folder-x-mahesh",
            account_id="acct-icloud",
        ),
        make_folder(
            "iCloud",
            "Job-Center",
            folder_id="folder-job-center",
            account_id="acct-icloud",
            parent_id="folder-x-mahesh",
        ),
        make_folder(
            "iCloud",
            "11th Sept - face to face Jackie",
            folder_id="folder-11th",
            account_id="acct-icloud",
            parent_id="folder-job-center",
        ),
        make_folder(
            "iCloud",
            "Recently Deleted",
            folder_id="folder-deleted",
            account_id="acct-icloud",
        ),
        make_folder("Google", "Work", folder_id="folder-work", account_id="acct-google"),
    ]
    notes = [
        make_note(
            "iCloud",
            "Notes",
            "Garden Plans",
            note_id="x-coredata://fake/ICNote/garden-plans",
            body_html=(
                "<h1>Garden Plans</h1>"
                "<p>Use sheep wool insulation on the south wall.</p>"
                "<ul><li class='checked'>Order sheathing</li></ul>"
            ),
            plaintext="Garden Plans\nUse sheep wool insulation on the south wall.",
            modified="2026-12-23T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "iCloud",
            "11th Sept - face to face Jackie",
            "Interview Notes",
            note_id="x-coredata://fake/ICNote/interview-notes",
            body_html="<h1>Interview Notes</h1><div>Interview notes for Thursday.</div>",
            plaintext="Interview Notes\nInterview notes for Thursday.",
            modified="2026-12-22T12:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-11th",
        ),
        make_note(
            "iCloud",
            "Hall",
            "Hall Note",
            note_id="x-coredata://fake/ICNote/hall-note",
            body_html="<h1>Hall Note</h1><div>Coat hooks by the hall door.</div>",
            plaintext="Hall Note\nCoat hooks by the hall door.",
            modified="2026-12-22T11:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-hall",
        ),
        make_note(
            "iCloud",
            "Notes",
            "Locked Diary",
            note_id="x-coredata://fake/ICNote/locked-diary",
            password_protected=True,
            modified="2026-12-22T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "iCloud",
            "Notes",
            "Photo Note",
            note_id="x-coredata://fake/ICNote/photo-note",
            body_html=(
                "<h1>Photo Note</h1><div>Oak gate measurement 900mm</div>"
                '<img src="data:image/png;base64,AAAA">'
            ),
            plaintext="Photo Note\nOak gate measurement 900mm",
            attachments=[{"name": "gate.png", "id": "att-1"}],
            has_attachments=True,
            attachment_count=1,
            modified="2026-12-21T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-notes",
        ),
        make_note(
            "Google",
            "Work",
            "Supplier List",
            note_id="x-coredata://fake/ICNote/supplier-list",
            body_html="<h1>Supplier List</h1><div>Oak timber merchant Coventry.</div>",
            plaintext="Supplier List\nOak timber merchant Coventry.",
            modified="2026-12-20T10:00:00Z",
            account_id="acct-google",
            folder_id="folder-work",
        ),
        make_note(
            "iCloud",
            "Recently Deleted",
            "Old Draft",
            note_id="x-coredata://fake/ICNote/old-draft",
            body_html="<div>old deleted content</div>",
            plaintext="old deleted content",
            modified="2026-12-19T10:00:00Z",
            account_id="acct-icloud",
            folder_id="folder-deleted",
        ),
    ]
    write_state(state_path, make_state(accounts=accounts, folders=folders, notes=notes))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get(url: str, timeout: float = 2.0) -> tuple[int, bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        return response.status, response.read()


def _wait_for_http(
    url: str,
    timeout: float,
    process: subprocess.Popen | None = None,
    log_path: Path | None = None,
) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        if process is not None and process.poll() is not None:
            log_tail = ""
            if log_path and log_path.exists():
                log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
            raise RuntimeError(
                f"Process exited early while waiting for {url}.\n{log_tail}"
            )
        try:
            status, _ = _http_get(url)
            if status == 200:
                return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
        time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for {url}: {last_error}")


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


@pytest.fixture(scope="session")
def fake_ollama():
    port = _free_port()
    log_path = ARTIFACTS_DIR / "fake_ollama.log"
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [
            sys.executable,
            str(E2E_DIR / "fake_ollama.py"),
            "--port",
            str(port),
        ],
        cwd=ROOT,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_for_http(
            f"http://127.0.0.1:{port}/",
            timeout=15,
            process=process,
            log_path=log_path,
        )
        yield f"http://127.0.0.1:{port}"
    finally:
        _stop_process(process)
        log_handle.close()


@pytest.fixture()
def stack(tmp_path, fake_ollama):
    backend_port = _free_port()
    frontend_port = _free_port()
    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backup"
    data_dir.mkdir()
    notes_state_path = tmp_path / "notes_state.json"
    _seed_fake_notes_state(notes_state_path)
    notes_command = shlex.join(
        [
            sys.executable,
            str(ROOT / "tests" / "fake_notes_mcp.py"),
            "--state",
            str(notes_state_path),
        ]
    )

    backend_log = tmp_path / "backend.log"
    frontend_log = tmp_path / "frontend.log"
    backend_handle = backend_log.open("w", encoding="utf-8")
    frontend_handle = frontend_log.open("w", encoding="utf-8")

    backend_env = os.environ.copy()
    backend_env.update(
        {
            "SB_AUTH_FILE": str(data_dir / "auth.json"),
            "SB_DB_PATH": str(data_dir / "second_brain.db"),
            "SB_PROJECTS_ROOT": str(data_dir / "projects"),
            "SB_TRASH_ROOT": str(data_dir / "trash"),
            "SB_QDRANT_PATH": str(data_dir / "qdrant_storage"),
            "SB_BACKUP_ROOT": str(backup_dir),
            "OLLAMA_BASE_URL": fake_ollama,
            "OLLAMA_CHAT_MODEL": "e2e-test-model",
            "OLLAMA_VISION_MODEL": "e2e-vision-model",
            "SB_NOTES_ENABLED": "1",
            "SB_NOTES_ATTACHMENT_EDITS_ENABLED": "1",
            "SB_NOTES_MCP_COMMAND": notes_command,
            "SB_NOTES_SYNC_INTERVAL_MINUTES": "15",
            "PYTHONUNBUFFERED": "1",
        }
    )

    backend_command = [
        sys.executable,
        str(E2E_DIR / "fake_backend.py"),
        "--host",
        "127.0.0.1",
        "--port",
        str(backend_port),
    ]
    backend = subprocess.Popen(
        backend_command,
        cwd=ROOT,
        env=backend_env,
        stdout=backend_handle,
        stderr=subprocess.STDOUT,
    )

    def restart_backend() -> None:
        nonlocal backend
        _stop_process(backend)
        backend = subprocess.Popen(
            backend_command,
            cwd=ROOT,
            env=backend_env,
            stdout=backend_handle,
            stderr=subprocess.STDOUT,
        )
        _wait_for_http(
            f"http://127.0.0.1:{backend_port}/health",
            timeout=30,
            process=backend,
            log_path=backend_log,
        )

    frontend_env = os.environ.copy()
    frontend_env.update(
        {
            "SB_API_BASE": f"http://127.0.0.1:{backend_port}",
            "PYTHONUNBUFFERED": "1",
        }
    )

    frontend = None
    try:
        _wait_for_http(
            f"http://127.0.0.1:{backend_port}/health",
            timeout=30,
            process=backend,
            log_path=backend_log,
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
            stdout=frontend_handle,
            stderr=subprocess.STDOUT,
        )
        _wait_for_http(
            f"http://127.0.0.1:{frontend_port}/_stcore/health",
            timeout=45,
            process=frontend,
            log_path=frontend_log,
        )
        yield SimpleNamespace(
            frontend_url=f"http://127.0.0.1:{frontend_port}",
            api_base=f"http://127.0.0.1:{backend_port}",
            data_dir=data_dir,
            backup_dir=backup_dir,
            notes_state_path=notes_state_path,
            backend_log=backend_log,
            frontend_log=frontend_log,
            backend=backend,
            frontend=frontend,
            restart_backend=restart_backend,
        )
    finally:
        if frontend is not None:
            _stop_process(frontend)
        _stop_process(backend)
        backend_handle.close()
        frontend_handle.close()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        browser_instance = playwright.chromium.launch(headless=True)
        yield browser_instance
        browser_instance.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"rep_{report.when}", report)


@pytest.fixture()
def page(request, browser, stack):
    context = browser.new_context(viewport={"width": 1500, "height": 1100})
    context.tracing.start(screenshots=True, snapshots=True, sources=True)
    page_instance = context.new_page()
    page_instance.set_default_timeout(15_000)
    page_instance.set_default_navigation_timeout(30_000)
    yield page_instance

    rep_call = getattr(request.node, "rep_call", None)
    failed = bool(rep_call and rep_call.failed)
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = request.node.name.replace("/", "_").replace("::", "_")
    if failed:
        try:
            page_instance.screenshot(
                path=str(ARTIFACTS_DIR / f"{safe_name}.png"),
                full_page=True,
            )
            context.tracing.stop(path=str(ARTIFACTS_DIR / f"{safe_name}-trace.zip"))
        except Exception:
            context.tracing.stop()
        log_parts = []
        for label, log_path in (
            ("BACKEND", stack.backend_log),
            ("FRONTEND", stack.frontend_log),
        ):
            if log_path.exists():
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-5000:]
                log_parts.append(f"===== {label} LOG TAIL =====\n{tail}")
        (ARTIFACTS_DIR / f"{safe_name}-logs.txt").write_text(
            "\n\n".join(log_parts), encoding="utf-8"
        )
    else:
        context.tracing.stop()
    context.close()
