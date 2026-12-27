from pathlib import Path
from unittest.mock import patch
import httpx2
from fastapi.testclient import TestClient

from backend.auth import create_session_token, revoke_session_token
from backend.config import get_chat_model, get_vision_model
from backend.main import app

client = TestClient(app)

def _auth_headers() -> tuple[str, dict[str, str]]:
    token = create_session_token("test-user")
    return token, {"Authorization": f"Bearer {token}"}

def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "model": get_chat_model(),
        "vision_model": get_vision_model(),
    }

def test_chat_requires_authentication():
    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 401

def test_chat_success_with_mocked_ollama(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "chat_test.db"))
    token, headers = _auth_headers()
    try:
        mock_result = {
            "reply": "Mocked local AI reply.",
            "input_tokens": 25,
            "output_tokens": 10,
            "total_tokens": 35,
        }
        with patch("backend.main.query_ollama", return_value=mock_result) as mock_fn:
            response = client.post("/chat", json={"message": "Hello"}, headers=headers)

        assert response.status_code == 200
        body = response.json()
        assert body["reply"] == "Mocked local AI reply."
        assert body["total_tokens"] == 35
        assert "conversation_id" in body
        mock_fn.assert_called_once()
    finally:
        revoke_session_token(token)

def test_chat_rejects_empty_message(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "chat_empty.db"))
    token, headers = _auth_headers()
    try:
        response = client.post("/chat", json={"message": "   "}, headers=headers)
        assert response.status_code == 400
    finally:
        revoke_session_token(token)

def test_chat_handles_ollama_connection_error(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "chat_err.db"))
    token, headers = _auth_headers()
    try:
        with patch(
            "backend.main.query_ollama",
            side_effect=httpx2.ConnectError("Connection refused"),
        ):
            response = client.post("/chat", json={"message": "Hello"}, headers=headers)

        assert response.status_code == 502
    finally:
        revoke_session_token(token)


def test_chat_handles_ollama_read_timeout_with_clear_504(
    tmp_path: Path, monkeypatch
):
    import backend.main as main

    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "chat_timeout.db"))
    monkeypatch.setenv("SB_CHAT_TIMEOUT_SECONDS", "120")
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    token, headers = _auth_headers()
    try:
        with patch(
            "backend.main.query_ollama",
            side_effect=httpx2.ReadTimeout("timed out"),
        ):
            response = client.post("/chat", json={"message": "Hello"}, headers=headers)

        assert response.status_code == 504
        assert "timed out after 120 seconds" in response.json()["detail"]
    finally:
        revoke_session_token(token)


def test_query_ollama_uses_configured_chat_timeout(monkeypatch):
    import backend.main as main

    monkeypatch.setenv("SB_CHAT_TIMEOUT_SECONDS", "123")
    seen: dict[str, float] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "message": {"content": "ok"},
                "prompt_eval_count": 1,
                "eval_count": 2,
            }

    class FakeClient:
        def __init__(self, timeout, trust_env) -> None:
            seen["timeout"] = float(timeout)
            assert trust_env is False

        def __enter__(self):
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def post(self, _url, json):
            return FakeResponse()

    monkeypatch.setattr(main.httpx2, "Client", FakeClient)
    result = main.query_ollama("Hello")
    assert seen["timeout"] == 123.0
    assert result["reply"] == "ok"


def test_chat_with_excluded_projects_withholds_prior_history(
    tmp_path: Path, monkeypatch
) -> None:
    import backend.main as main

    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "chat_exclude.db"))
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])

    histories: list[list[dict]] = []
    retrieve_exclusions: list[list[str] | None] = []

    def fake_retrieve(*_args, **kwargs):
        retrieve_exclusions.append(kwargs.get("excluded_project_ids"))
        return []

    def fake_query(_message, **kwargs):
        histories.append(list(kwargs.get("history") or []))
        return {
            "reply": "Mocked local AI reply.",
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
        }

    monkeypatch.setattr(main, "hybrid_retrieve", fake_retrieve)
    monkeypatch.setattr(main, "query_ollama", fake_query)

    token, headers = _auth_headers()
    try:
        first = client.post("/chat", json={"message": "First question"}, headers=headers)
        assert first.status_code == 200
        conv_id = first.json()["conversation_id"]

        excluded = client.post(
            "/chat",
            json={
                "message": "Second question",
                "conversation_id": conv_id,
                "excluded_project_ids": ["project-1"],
            },
            headers=headers,
        )
        assert excluded.status_code == 200

        included = client.post(
            "/chat",
            json={
                "message": "Third question",
                "conversation_id": conv_id,
            },
            headers=headers,
        )
        assert included.status_code == 200

        assert histories[0] == []
        assert histories[1] == []
        assert len(histories[2]) == 4
        assert retrieve_exclusions[1] == ["project-1"]
    finally:
        revoke_session_token(token)
