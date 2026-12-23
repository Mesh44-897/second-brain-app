from fastapi.testclient import TestClient

from backend.auth import revoke_session_token
from backend.main import app


def test_setup_validation_guard_login_and_logout_revocation(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))

    tokens: list[str] = []
    try:
        with TestClient(app) as client:
            assert client.get("/api/auth/status").json() == {"configured": False}

            empty_user = client.post(
                "/api/auth/setup",
                json={"username": "   ", "password": "strong-local-password"},
            )
            assert empty_user.status_code == 400
            assert "Username" in empty_user.json()["detail"]

            short_password = client.post(
                "/api/auth/setup",
                json={"username": "test-user", "password": "short"},
            )
            assert short_password.status_code == 400
            assert "8 characters" in short_password.json()["detail"]

            setup = client.post(
                "/api/auth/setup",
                json={"username": "test-user", "password": "strong-local-password"},
            )
            assert setup.status_code == 200
            tokens.append(setup.json()["token"])

            assert client.get("/api/auth/status").json() == {"configured": True}
            second_setup = client.post(
                "/api/auth/setup",
                json={"username": "other", "password": "another-strong-password"},
            )
            assert second_setup.status_code == 409
            assert "already configured" in second_setup.json()["detail"]

            wrong_user = client.post(
                "/api/auth/login",
                json={"username": "someone", "password": "strong-local-password"},
            )
            assert wrong_user.status_code == 401
            wrong_password = client.post(
                "/api/auth/login",
                json={"username": "test-user", "password": "wrong-password"},
            )
            assert wrong_password.status_code == 401
            assert wrong_password.json() == {
                "detail": "Invalid username or password."
            }

            # A short wrong password must be rejected as normal invalid
            # credentials, not crash in password hashing with a 500.
            short_wrong_password = client.post(
                "/api/auth/login",
                json={"username": "test-user", "password": "bad"},
            )
            assert short_wrong_password.status_code == 401
            assert short_wrong_password.json() == {
                "detail": "Invalid username or password."
            }

            login = client.post(
                "/api/auth/login",
                json={"username": "test-user", "password": "strong-local-password"},
            )
            assert login.status_code == 200
            token = login.json()["token"]
            tokens.append(token)
            headers = {"Authorization": f"Bearer {token}"}

            assert client.get("/api/projects", headers=headers).status_code == 200
            assert client.post("/api/auth/logout", headers=headers).status_code == 200
            assert client.get("/api/projects", headers=headers).status_code == 401
            assert client.post("/chat", json={"message": "hello"}, headers=headers).status_code == 401
    finally:
        for token in tokens:
            revoke_session_token(token)
