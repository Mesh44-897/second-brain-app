import httpx2
from fastapi.testclient import TestClient

from backend import main
from backend.research import ResearchSearchError, create_research_proposal, list_pending_research


def _setup_client(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))
    return TestClient(main.app)


def test_reindex_embedding_failure_returns_clear_502(tmp_path, monkeypatch) -> None:
    def failing_sync(**_kwargs):
        raise httpx2.ConnectError("embedding service unavailable")

    monkeypatch.setattr(main, "sync_all_indexes", failing_sync)
    with _setup_client(tmp_path, monkeypatch) as client:
        setup = client.post(
            "/api/auth/setup",
            json={"username": "test-user", "password": "strong-local-password"},
        )
        headers = {"Authorization": f"Bearer {setup.json()['token']}"}
        response = client.post("/api/reindex", headers=headers)

    assert response.status_code == 502
    assert "Local Ollama embedding error during reindex" in response.json()["detail"]


def test_research_search_failure_api_returns_502_and_keeps_pending(
    tmp_path, monkeypatch
) -> None:
    def fail_search(query, max_results=5):
        raise ConnectionError("DuckDuckGo unreachable")

    original_decide = main.decide_research_proposal

    def decide_with_failing_search(approval_id, approve, db_path, **_kwargs):
        return original_decide(
            approval_id,
            approve=approve,
            db_path=db_path,
            search_fn=fail_search,
        )

    monkeypatch.setattr(main, "decide_research_proposal", decide_with_failing_search)
    with _setup_client(tmp_path, monkeypatch) as client:
        setup = client.post(
            "/api/auth/setup",
            json={"username": "test-user", "password": "strong-local-password"},
        )
        headers = {"Authorization": f"Bearer {setup.json()['token']}"}

        created = client.post(
            "/api/research/propose",
            json={"query": "UK interest rate current"},
            headers=headers,
        )
        assert created.status_code == 200
        approval_id = created.json()["request"]["id"]

        response = client.post(
            f"/api/research/{approval_id}/decide",
            json={"approve": True},
            headers=headers,
        )
        assert response.status_code == 502
        assert "Public search failed" in response.json()["detail"]
        assert "DuckDuckGo unreachable" in response.json()["detail"]

        pending = client.get("/api/research/pending", headers=headers)
        assert [item["id"] for item in pending.json()["requests"]] == [approval_id]

        # A missing approval ID is a clear 404, and an empty query is a 400.
        missing = client.post(
            "/api/research/missing-id/decide",
            json={"approve": True},
            headers=headers,
        )
        assert missing.status_code == 404
        empty = client.post(
            "/api/research/propose",
            json={"query": "   "},
            headers=headers,
        )
        assert empty.status_code == 400
