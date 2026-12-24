import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend import config
from backend.auth import create_session_token, revoke_session_token
from backend.config import (
    get_chat_model,
    get_embed_model,
    get_vision_model,
    read_config_file,
    resolve_setting,
    update_config_file,
)
from backend.main import app


def test_config_env_has_model_settings_and_getters_match(monkeypatch) -> None:
    monkeypatch.delenv("OLLAMA_CHAT_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_EMBED_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_VISION_MODEL", raising=False)

    values = read_config_file(config.CONFIG_FILE)
    assert values.get("OLLAMA_CHAT_MODEL")
    assert values.get("OLLAMA_EMBED_MODEL")
    assert values.get("OLLAMA_VISION_MODEL")
    assert get_chat_model() == values["OLLAMA_CHAT_MODEL"]
    assert get_embed_model() == values["OLLAMA_EMBED_MODEL"]
    assert get_vision_model() == values["OLLAMA_VISION_MODEL"]


def test_resolve_setting_precedence_env_over_file_over_default(tmp_path: Path) -> None:
    config_file = tmp_path / "config.env"
    config_file.write_text(
        "# comment\n"
        "export OLLAMA_CHAT_MODEL='file-chat'\n"
        'OLLAMA_EMBED_MODEL="file-embed"\n',
        encoding="utf-8",
    )

    assert (
        resolve_setting(
            "OLLAMA_CHAT_MODEL", "fallback", config_file=config_file, environ={}
        )
        == "file-chat"
    )
    assert (
        resolve_setting(
            "OLLAMA_CHAT_MODEL",
            "fallback",
            config_file=config_file,
            environ={"OLLAMA_CHAT_MODEL": "env-chat"},
        )
        == "env-chat"
    )
    assert (
        resolve_setting(
            "OLLAMA_EMBED_MODEL", "fallback", config_file=config_file, environ={}
        )
        == "file-embed"
    )
    assert (
        resolve_setting("MISSING_KEY", "fallback", config_file=config_file, environ={})
        == "fallback"
    )
    assert (
        resolve_setting(
            "OLLAMA_CHAT_MODEL",
            "fallback",
            config_file=tmp_path / "missing.env",
            environ={},
        )
        == "fallback"
    )


def test_getters_follow_environment_override(monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_CHAT_MODEL", "custom-chat:14b")
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "custom-embed")
    monkeypatch.setenv("OLLAMA_VISION_MODEL", "custom-vision:8b")
    assert get_chat_model() == "custom-chat:14b"
    assert get_embed_model() == "custom-embed"
    assert get_vision_model() == "custom-vision:8b"


def test_update_config_file_updates_in_place_and_appends(tmp_path: Path) -> None:
    path = tmp_path / "config.env"
    path.write_text(
        "# keep this comment\n"
        "OLLAMA_CHAT_MODEL=old-model\n"
        "OLLAMA_EMBED_MODEL=embed-model\n"
        "OLLAMA_CHAT_MODEL=duplicate\n",
        encoding="utf-8",
    )

    update_config_file("OLLAMA_CHAT_MODEL", "new-model", path=path)
    text = path.read_text(encoding="utf-8")
    assert "# keep this comment" in text
    assert "OLLAMA_EMBED_MODEL=embed-model" in text
    assert text.count("OLLAMA_CHAT_MODEL=") == 1
    assert "OLLAMA_CHAT_MODEL=new-model" in text

    update_config_file("NEW_KEY", "new-value", path=path)
    assert "NEW_KEY=new-value" in path.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        update_config_file("BAD KEY", "x", path=path)
    with pytest.raises(ValueError):
        update_config_file("VALID_KEY", "line1\nline2", path=path)
    with pytest.raises(ValueError):
        update_config_file("VALID_KEY", "   ", path=path)


def test_config_cli_show_and_set_chat_model(tmp_path: Path, monkeypatch, capsys) -> None:
    config_path = tmp_path / "config.env"
    config_path.write_text("OLLAMA_CHAT_MODEL=cli-model\n", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", config_path)
    monkeypatch.delenv("OLLAMA_CHAT_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_EMBED_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_VISION_MODEL", raising=False)

    assert config.main(["show"]) == 0
    show_output = capsys.readouterr().out
    assert "Chat model:   cli-model" in show_output
    assert "Embed model:  nomic-embed-text" in show_output
    assert "Vision model: qwen3-vl:8b" in show_output

    assert config.main(["set-chat-model", "qwen3:14b"]) == 0
    assert read_config_file(config_path)["OLLAMA_CHAT_MODEL"] == "qwen3:14b"
    assert "qwen3:14b" in capsys.readouterr().out

    assert config.main(["set-vision-model", "qwen3-vl:8b"]) == 0
    assert read_config_file(config_path)["OLLAMA_VISION_MODEL"] == "qwen3-vl:8b"
    assert "qwen3-vl:8b" in capsys.readouterr().out


def test_health_and_chat_follow_configured_model(tmp_path: Path, monkeypatch) -> None:
    import backend.main as main

    db_path = tmp_path / "configured_model.db"
    monkeypatch.setenv("SB_DB_PATH", str(db_path))
    monkeypatch.setenv("OLLAMA_CHAT_MODEL", "configured-chat:14b")
    monkeypatch.setenv("OLLAMA_VISION_MODEL", "configured-vision:8b")
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])

    token = create_session_token("test-user")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        client = TestClient(app)
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "model": "configured-chat:14b",
            "vision_model": "configured-vision:8b",
        }

        mock_result = {
            "reply": "Mocked local AI reply.",
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
        }
        with patch("backend.main.query_ollama", return_value=mock_result) as mock_fn:
            chat = client.post(
                "/chat", json={"message": "Hello"}, headers=headers
            )
        assert chat.status_code == 200
        assert chat.json()["model"] == "configured-chat:14b"
        assert mock_fn.call_args.kwargs["model"] == "configured-chat:14b"

        with sqlite3.connect(db_path) as conn:
            stored_model = conn.execute(
                "SELECT model FROM messages WHERE role = 'assistant' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        assert stored_model == "configured-chat:14b"
    finally:
        revoke_session_token(token)


def test_eval_suite_uses_configured_model(monkeypatch) -> None:
    from tests.evals import run_evals

    seen_models: list[str] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "message": {"content": "ok"},
                "eval_count": 1,
                "prompt_eval_count": 1,
            }

    class FakeClient:
        def __init__(self, timeout, trust_env) -> None:
            self.timeout = timeout
            self.trust_env = trust_env

        def __enter__(self):
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def post(self, url, json):
            seen_models.append(json["model"])
            return FakeResponse()

    monkeypatch.setattr(run_evals, "get_chat_model", lambda: "configured-eval-model")
    monkeypatch.setattr(run_evals.httpx2, "Client", FakeClient)

    report = run_evals.run_eval_suite()
    assert report["model"] == "configured-eval-model"
    assert len(seen_models) == 5
    assert set(seen_models) == {"configured-eval-model"}
