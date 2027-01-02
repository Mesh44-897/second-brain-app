import plistlib
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
TEMPLATES_DIR = SCRIPTS_DIR / "launchd"


def _render_template(template_path: Path) -> str:
    text = template_path.read_text(encoding="utf-8")
    return (
        text.replace("__APP_DIR__", str(ROOT))
        .replace("__PYTHON__", str(ROOT / ".venv" / "bin" / "python"))
        .replace("__LOG_DIR__", str(ROOT / "second-brain-data" / "logs"))
    )


def test_launchd_templates_are_valid_and_loopback_only() -> None:
    expected_labels = {
        "com.secondbrain.backend",
        "com.secondbrain.frontend",
        "com.secondbrain.backup",
    }
    templates = sorted(TEMPLATES_DIR.glob("*.plist.template"))
    assert {path.name.removesuffix(".plist.template") for path in templates} == expected_labels

    for template in templates:
        rendered = _render_template(template)
        assert "0.0.0.0" not in rendered
        assert "__APP_DIR__" not in rendered
        assert "__PYTHON__" not in rendered
        assert "__LOG_DIR__" not in rendered
        plist = plistlib.loads(rendered.encode("utf-8"))
        assert plist["Label"] == template.name.removesuffix(".plist.template")
        assert plist["WorkingDirectory"] == str(ROOT)
        assert isinstance(plist["ProgramArguments"], list)
        assert plist["StandardOutPath"].startswith(
            str(ROOT / "second-brain-data" / "logs")
        )

    backend_plist = plistlib.loads(
        _render_template(TEMPLATES_DIR / "com.secondbrain.backend.plist.template").encode()
    )
    backend_args = backend_plist["ProgramArguments"]
    assert backend_args[:4] == [str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn", "backend.main:app"]
    assert "127.0.0.1" in backend_args
    assert "8000" in backend_args
    assert backend_plist["RunAtLoad"] is True

    frontend_plist = plistlib.loads(
        _render_template(TEMPLATES_DIR / "com.secondbrain.frontend.plist.template").encode()
    )
    frontend_args = frontend_plist["ProgramArguments"]
    assert "--server.address=127.0.0.1" in frontend_args
    assert "--server.port=8501" in frontend_args
    assert frontend_plist["RunAtLoad"] is True

    backup_plist = plistlib.loads(
        _render_template(TEMPLATES_DIR / "com.secondbrain.backup.plist.template").encode()
    )
    backup_args = backup_plist["ProgramArguments"]
    assert backup_args[-3:] == ["-m", "backend.backups", "create"]
    assert backup_plist["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    assert backup_plist["RunAtLoad"] is False


def test_operations_scripts_are_executable_and_valid() -> None:
    for name in ("ops.sh", "install_launchd.sh", "uninstall_launchd.sh"):
        script = SCRIPTS_DIR / name
        assert script.is_file()
        assert script.stat().st_mode & 0o111
        subprocess.run(["/bin/bash", "-n", str(script)], check=True)

    ops_text = (SCRIPTS_DIR / "ops.sh").read_text(encoding="utf-8")
    for label in (
        "com.secondbrain.backend",
        "com.secondbrain.frontend",
        "com.secondbrain.backup",
    ):
        assert label in ops_text
    assert "0.0.0.0" not in ops_text
    assert "127.0.0.1" in ops_text
    for command in (
        "start",
        "stop",
        "restart",
        "status",
        "backup",
        "notes",
        "model",
        "vision-model",
    ):
        assert command in ops_text
    assert "backend.config" in ops_text
    assert "backend.notes_mcp" in ops_text
    assert "notes_command" in ops_text
    assert (ROOT / "config.env").is_file()

    install_text = (SCRIPTS_DIR / "install_launchd.sh").read_text(encoding="utf-8")
    assert "__APP_DIR__" in install_text
    assert "__PYTHON__" in install_text
    assert "__LOG_DIR__" in install_text
    assert "launchctl bootstrap" in install_text


def test_frontend_notes_refresh_timeout_exceeds_backend_sync_time() -> None:
    frontend_text = (ROOT / "frontend" / "app.py").read_text(encoding="utf-8")
    assert "API_NOTES_REFRESH_TIMEOUT_SECONDS = 1200.0" in frontend_text
    assert '"/api/notes/refresh"' in frontend_text
    refresh_call = frontend_text.split('"/api/notes/refresh"', 1)[1].split(")", 1)[0]
    assert "timeout=API_NOTES_REFRESH_TIMEOUT_SECONDS" in refresh_call


def test_frontend_notes_decision_timeout_covers_slow_notes_writes() -> None:
    frontend_text = (ROOT / "frontend" / "app.py").read_text(encoding="utf-8")
    assert "API_NOTES_DECISION_TIMEOUT_SECONDS = 1200.0" in frontend_text
    for approve in ("True", "False"):
        marker = f'{{"approve": {approve}}},'
        assert marker in frontend_text
        chunk = frontend_text.split(marker, 1)[1][:160]
        assert "timeout=API_NOTES_DECISION_TIMEOUT_SECONDS" in chunk
    assert "Apple Notes approval is still running on the backend" in frontend_text
    assert "except httpx2.ReadTimeout:" in frontend_text


def test_frontend_chat_timeout_exceeds_backend_and_reports_friendly_errors() -> None:
    frontend_text = (ROOT / "frontend" / "app.py").read_text(encoding="utf-8")
    config_text = (ROOT / "backend" / "config.py").read_text(encoding="utf-8")
    main_text = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    assert "DEFAULT_CHAT_TIMEOUT_SECONDS = 300.0" in config_text
    assert "API_CHAT_TIMEOUT_SECONDS = 330.0" in frontend_text
    chat_call = frontend_text.split('"/chat"', 1)[1].split(")\n", 1)[0]
    assert "timeout=API_CHAT_TIMEOUT_SECONDS" in chat_call
    assert "except httpx2.ReadTimeout:" in frontend_text
    assert "except httpx2.RequestError:" in frontend_text
    assert "timeout=get_chat_timeout_seconds()" in main_text
    assert "except httpx2.TimeoutException as exc:" in main_text
