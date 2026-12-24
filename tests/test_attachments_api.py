import base64
import io
from pathlib import Path
from types import SimpleNamespace

import httpx2
from fastapi.testclient import TestClient
from PIL import Image

import backend.main as main
from backend.auth import create_session_token, revoke_session_token
from backend.chat_store import get_conversation_messages
from backend.config import get_chat_model, get_vision_model
from backend.projects import create_project, list_projects

client = TestClient(main.app)


def make_png(color: tuple[int, int, int] = (32, 96, 160)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 10), color).save(buffer, format="PNG")
    return buffer.getvalue()


def setup_app(tmp_path: Path, monkeypatch) -> tuple[Path, Path, str, dict[str, str]]:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "app.db"
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(projects_root))
    monkeypatch.setenv("SB_DB_PATH", str(db_path))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))
    monkeypatch.setenv("SB_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setenv("SB_DATA_DIR", str(tmp_path / "data"))
    create_project(
        display_name="Garden Gate",
        start_year=2026,
        starter_files=["README.md", "decisions.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    create_project(
        display_name="Private Shed",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    token = create_session_token("test-user")
    return projects_root, db_path, token, {"Authorization": f"Bearer {token}"}


def upload_image(
    headers: dict[str, str],
    data: bytes | None = None,
    *,
    slug: str = "garden-gate",
    filename: str = "Gate Design.png",
    caption: str | None = "Oak gate",
    prefix: str = "",
) -> dict:
    payload = base64.b64encode(data or make_png()).decode("ascii")
    response = client.post(
        f"/api/projects/2026/{slug}/attachments",
        json={
            "filename": filename,
            "content_base64": prefix + payload,
            "caption": caption,
        },
        headers=headers,
    )
    return response


def test_attachment_api_upload_list_read_trash_restore_and_auth(
    tmp_path: Path, monkeypatch
) -> None:
    _projects_root, _db_path, token, headers = setup_app(tmp_path, monkeypatch)
    try:
        assert client.get("/api/projects/2026/garden-gate/attachments").status_code == 401
        assert upload_image({}).status_code == 401

        png = make_png()
        response = upload_image(
            headers,
            png,
            filename="Oak Gate.png",
            caption="Front elevation",
            prefix="data:image/png;base64,",
        )
        assert response.status_code == 200, response.text
        item = response.json()["attachment"]
        filename = item["filename"]
        assert filename.startswith("oak-gate-")
        assert filename.endswith(".png")
        assert item["caption"] == "Front elevation"
        assert item["width"] == 16 and item["height"] == 10

        listed = client.get(
            "/api/projects/2026/garden-gate/attachments", headers=headers
        )
        assert listed.status_code == 200
        assert [a["filename"] for a in listed.json()["attachments"]] == [filename]

        image_response = client.get(
            f"/api/projects/2026/garden-gate/attachments/{filename}",
            headers=headers,
        )
        assert image_response.status_code == 200
        assert image_response.content == png
        assert image_response.headers["content-type"] == "image/png"
        assert image_response.headers["cache-control"] == "no-store"
        assert image_response.headers["x-content-type-options"] == "nosniff"

        assert (
            client.get(
                "/api/projects/2026/garden-gate/attachments/missing.png",
                headers=headers,
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/projects/2026/garden-gate/attachments/..%2FREADME.md",
                headers=headers,
            ).status_code
            in (400, 404)
        )

        wrong = client.post(
            f"/api/projects/2026/garden-gate/attachments/{filename}/trash",
            json={"confirm_filename": "wrong.png"},
            headers=headers,
        )
        assert wrong.status_code == 400

        trashed = client.post(
            f"/api/projects/2026/garden-gate/attachments/{filename}/trash",
            json={"confirm_filename": filename},
            headers=headers,
        )
        assert trashed.status_code == 200
        trash_id = trashed.json()["trashed"]["trash_id"]
        assert (
            client.get(
                "/api/projects/2026/garden-gate/attachments", headers=headers
            ).json()["attachments"]
            == []
        )

        restored = client.post(
            "/api/trash/restore",
            json={"trash_id": trash_id},
            headers=headers,
        )
        assert restored.status_code == 200
        assert restored.json()["restored"]["attachment_metadata"]["caption"] == "Front elevation"

        listed_again = client.get(
            "/api/projects/2026/garden-gate/attachments", headers=headers
        ).json()["attachments"]
        assert len(listed_again) == 1
        assert listed_again[0]["caption"] == "Front elevation"
        assert listed_again[0]["source_url"] is None
    finally:
        revoke_session_token(token)


def test_attachment_api_upload_validation_and_url_import_blocks_private(
    tmp_path: Path, monkeypatch
) -> None:
    _projects_root, _db_path, token, headers = setup_app(tmp_path, monkeypatch)
    try:
        empty = client.post(
            "/api/projects/2026/garden-gate/attachments",
            json={"filename": "empty.png", "content_base64": ""},
            headers=headers,
        )
        assert empty.status_code == 400

        bad_base64 = client.post(
            "/api/projects/2026/garden-gate/attachments",
            json={"filename": "bad.png", "content_base64": "***not-base64***"},
            headers=headers,
        )
        assert bad_base64.status_code == 400

        svg = upload_image(
            headers,
            b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>",
            filename="vector.svg",
        )
        assert svg.status_code == 400
        assert "Unsupported" in svg.json()["detail"]

        missing_project = upload_image(headers, slug="missing-project")
        assert missing_project.status_code == 404

        blocked = client.post(
            "/api/projects/2026/garden-gate/attachments/import-url",
            json={"url": "http://127.0.0.1:8000/health"},
            headers=headers,
        )
        assert blocked.status_code == 400
        assert "local/private" in blocked.json()["detail"]

        credentials = client.post(
            "/api/projects/2026/garden-gate/attachments/import-url",
            json={"url": "https://user:secret@example.test/image.png"},
            headers=headers,
        )
        assert credentials.status_code == 400
        assert "credentials" in credentials.json()["detail"]

        assert (
            client.post(
                "/api/projects/2026/garden-gate/attachments/import-url",
                json={"url": "https://example.test/image.png"},
            ).status_code
            == 401
        )
    finally:
        revoke_session_token(token)


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.request = httpx2.Request("POST", "http://127.0.0.1:11434/api/chat")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx2.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=self.request,
                response=self,
            )

    def json(self) -> dict:
        return self._payload


class _FakeOllamaClient:
    def __init__(self, payloads: list[dict], status_code: int = 200) -> None:
        self.payloads = payloads
        self.status_code = status_code
        self.requests: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def post(self, url: str, json: dict):
        self.requests.append({"url": url, "json": json})
        return _FakeResponse(self.payloads.pop(0), status_code=self.status_code)


def test_chat_uses_vision_model_sends_and_persists_attachments(
    tmp_path: Path, monkeypatch
) -> None:
    _projects_root, db_path, token, headers = setup_app(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    png = make_png((10, 20, 30))
    uploaded = upload_image(headers, png, caption="Gate photo")
    assert uploaded.status_code == 200
    item = uploaded.json()["attachment"]
    attachment_path = f"{item['project_rel_path']}/attachments/{item['filename']}"

    fake_client = _FakeOllamaClient(
        [
            {
                "message": {"content": "I can see a gate."},
                "prompt_eval_count": 12,
                "eval_count": 4,
            },
            {
                "message": {"content": "Follow-up without new image."},
                "prompt_eval_count": 8,
                "eval_count": 3,
            },
        ]
    )
    monkeypatch.setattr(main.httpx2, "Client", lambda **_kwargs: fake_client)
    try:
        response = client.post(
            "/chat",
            json={
                "message": "What is in this image?",
                "attachment_paths": [attachment_path, attachment_path],
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["model"] == get_vision_model()
        assert body["reply"] == "I can see a gate."
        assert len(body["attachments"]) == 1
        assert body["attachments"][0]["filename"] == item["filename"]
        assert body["attachments"][0]["caption"] == "Gate photo"
        assert "bytes" not in body["attachments"][0]

        first_payload = fake_client.requests[0]["json"]
        assert first_payload["model"] == get_vision_model()
        user_message = first_payload["messages"][-1]
        assert user_message["role"] == "user"
        assert user_message["images"] == [base64.b64encode(png).decode("ascii")]

        conversation_id = body["conversation_id"]
        persisted = get_conversation_messages(conversation_id, db_path=db_path)
        assert persisted[0]["attachments"][0]["filename"] == item["filename"]
        assert persisted[1]["model"] == get_vision_model()

        followup = client.post(
            "/chat",
            json={
                "message": "Tell me more",
                "conversation_id": conversation_id,
            },
            headers=headers,
        )
        assert followup.status_code == 200, followup.text
        assert followup.json()["model"] == get_chat_model()
        second_payload = fake_client.requests[1]["json"]
        assert second_payload["model"] == get_chat_model()
        assert second_payload["messages"][-1].get("images") is None
        history_user = second_payload["messages"][1]
        assert history_user["role"] == "user"
        assert history_user["images"] == [base64.b64encode(png).decode("ascii")]
    finally:
        revoke_session_token(token)


def test_chat_attachment_exclusion_limits_and_missing_vision_model(
    tmp_path: Path, monkeypatch
) -> None:
    _projects_root, db_path, token, headers = setup_app(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    projects = list_projects(db_path=db_path)
    garden = next(p for p in projects if p["relative_path"] == "2026/garden-gate")
    uploaded = upload_image(headers, caption="Hidden photo")
    assert uploaded.status_code == 200
    item = uploaded.json()["attachment"]
    attachment_path = f"2026/garden-gate/attachments/{item['filename']}"
    query_calls: list[dict] = []

    def fake_query(*_args, **kwargs):
        query_calls.append(kwargs)
        return {
            "reply": "ok",
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
        }

    monkeypatch.setattr(main, "query_ollama", fake_query)
    try:
        excluded = client.post(
            "/chat",
            json={
                "message": "Describe it",
                "attachment_paths": [attachment_path],
                "excluded_project_ids": [garden["id"]],
            },
            headers=headers,
        )
        assert excluded.status_code == 400
        assert "excluded project" in excluded.json()["detail"].lower()
        assert query_calls == []

        malformed = client.post(
            "/chat",
            json={"message": "Describe", "attachment_paths": ["../etc/passwd"]},
            headers=headers,
        )
        assert malformed.status_code == 400

        empty_path = client.post(
            "/chat",
            json={"message": "Describe", "attachment_paths": [""]},
            headers=headers,
        )
        assert empty_path.status_code == 400

        missing = client.post(
            "/chat",
            json={
                "message": "Describe",
                "attachment_paths": ["2026/garden-gate/attachments/nope.png"],
            },
            headers=headers,
        )
        assert missing.status_code == 404

        paths: list[str] = []
        for index in range(7):
            response = upload_image(
                headers,
                make_png((index * 20, 40, 80)),
                filename=f"shot-{index}.png",
            )
            assert response.status_code == 200
            uploaded_item = response.json()["attachment"]
            paths.append(
                f"2026/garden-gate/attachments/{uploaded_item['filename']}"
            )
        too_many = client.post(
            "/chat",
            json={"message": "All of them", "attachment_paths": paths},
            headers=headers,
        )
        assert too_many.status_code == 400
        assert "at most 6" in too_many.json()["detail"]

        monkeypatch.setattr(main, "MAX_CHAT_ATTACHMENT_BYTES", 8)
        too_big = client.post(
            "/chat",
            json={"message": "Big one", "attachment_paths": [attachment_path]},
            headers=headers,
        )
        assert too_big.status_code == 400
        assert "20 MB" in too_big.json()["detail"]
        monkeypatch.setattr(main, "MAX_CHAT_ATTACHMENT_BYTES", 20 * 1024 * 1024)

        monkeypatch.setattr(
            main,
            "query_ollama",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                httpx2.HTTPStatusError(
                    "404 Not Found",
                    request=httpx2.Request("POST", "http://127.0.0.1:11434/api/chat"),
                    response=_FakeResponse({}, status_code=404),
                )
            ),
        )
        missing_model = client.post(
            "/chat",
            json={"message": "Describe it", "attachment_paths": [attachment_path]},
            headers=headers,
        )
        assert missing_model.status_code == 502
        detail = missing_model.json()["detail"]
        assert get_vision_model() in detail
        assert f"ollama pull {get_vision_model()}" in detail
    finally:
        revoke_session_token(token)
