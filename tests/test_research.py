from pathlib import Path
import pytest

from backend.research import (
    create_research_proposal,
    decide_research_proposal,
    extract_research_from_reply,
    list_pending_research,
)

def test_extract_research_from_reply() -> None:
    raw = (
        "Let me check current Coventry timber suppliers.\n"
        '<<<RESEARCH {"query": "timber merchants wood suppliers Coventry UK"} RESEARCH>>>'
    )
    clean, query = extract_research_from_reply(raw)
    assert "<<<RESEARCH" not in clean
    assert query == "timber merchants wood suppliers Coventry UK"

def test_public_research_requires_approval_and_blocks_replay(tmp_path: Path) -> None:
    db_path = tmp_path / "research.db"
    sent_queries: list[str] = []

    def fake_search(query: str, max_results: int) -> list[dict]:
        sent_queries.append(query)
        return [
            {
                "title": "Coventry Timber Merchants",
                "url": "https://example.co.uk",
                "snippet": "Softwood and hardwood stockists in Coventry.",
            }
        ]

    proposal = create_research_proposal(
        "timber merchants wood suppliers Coventry UK",
        db_path=db_path,
    )
    assert sent_queries == []
    assert len(list_pending_research(db_path=db_path)) == 1

    outcome = decide_research_proposal(
        proposal["id"],
        approve=True,
        db_path=db_path,
        search_fn=fake_search,
    )
    assert outcome["status"] == "executed"
    assert sent_queries == ["timber merchants wood suppliers Coventry UK"]
    assert len(list_pending_research(db_path=db_path)) == 0

    with pytest.raises(RuntimeError):
        decide_research_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            search_fn=fake_search,
        )


def test_chat_research_fallback_never_queues_raw_private_question(
    tmp_path: Path, monkeypatch
) -> None:
    import httpx2
    from fastapi.testclient import TestClient
    import backend.main as main

    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))

    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        main,
        "query_ollama",
        lambda *_args, **_kwargs: {
            "reply": "I cannot browse live data, so I cannot answer that directly.",
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
        },
    )

    def fail_query_generation(*_args, **_kwargs) -> str:
        raise httpx2.HTTPError("simulated sanitizer outage")

    monkeypatch.setattr(main, "generate_public_search_query", fail_query_generation)

    with TestClient(main.app) as client:
        setup = client.post(
            "/api/auth/setup",
            json={"username": "test-user", "password": "strong-local-password"},
        )
        assert setup.status_code == 200
        headers = {"Authorization": f"Bearer {setup.json()['token']}"}

        private_prompt = "My savings balance is £98,765.43 - check UK interest rates"
        chat = client.post(
            "/chat",
            json={"message": private_prompt, "project_rel_path": None},
            headers=headers,
        )
        assert chat.status_code == 200
        body = chat.json()
        assert body["pending_research"] is None
        assert "nothing was queued" in body["reply"]
        assert "£98,765.43" not in body["reply"]

        pending = client.get("/api/research/pending", headers=headers).json()["requests"]
        assert pending == []

    import sqlite3

    with sqlite3.connect(tmp_path / "app.db") as conn:
        rows = conn.execute(
            "SELECT target_path FROM approval_requests WHERE action_type = 'public_research'"
        ).fetchall()
    assert rows == []


def test_chat_research_fallback_queues_only_distilled_public_query(
    tmp_path: Path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient
    import backend.main as main

    monkeypatch.setenv("SB_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("SB_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("SB_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("SB_TRASH_ROOT", str(tmp_path / "trash"))
    monkeypatch.setenv("SB_QDRANT_PATH", str(tmp_path / "qdrant"))

    monkeypatch.setattr(main, "sync_all_indexes", lambda **_kwargs: {})
    monkeypatch.setattr(main, "hybrid_retrieve", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        main,
        "query_ollama",
        lambda *_args, **_kwargs: {
            "reply": "I cannot browse live data, so I cannot answer that directly.",
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
        },
    )
    monkeypatch.setattr(
        main,
        "generate_public_search_query",
        lambda *_args, **_kwargs: "UK interest rate current",
    )

    with TestClient(main.app) as client:
        setup = client.post(
            "/api/auth/setup",
            json={"username": "test-user", "password": "strong-local-password"},
        )
        headers = {"Authorization": f"Bearer {setup.json()['token']}"}

        chat = client.post(
            "/chat",
            json={
                "message": "My private savings balance is £98,765.43 - check UK interest rates",
                "project_rel_path": None,
            },
            headers=headers,
        )
        assert chat.status_code == 200
        pending = chat.json()["pending_research"]
        assert pending is not None
        assert pending["query"] == "UK interest rate current"
        assert "98,765.43" not in pending["query"]


def test_research_validation_truncation_and_multiple_pending(tmp_path: Path) -> None:
    from backend.research import clean_search_query

    db_path = tmp_path / "research.db"
    with pytest.raises(ValueError):
        create_research_proposal("   \n\t ", db_path=db_path)

    long_query = "  timber   suppliers\n" + ("x" * 300)
    cleaned = clean_search_query(long_query)
    assert "\n" not in cleaned
    assert len(cleaned) == 120
    assert cleaned.startswith("timber suppliers ")

    first = create_research_proposal("timber suppliers Coventry UK", db_path=db_path)
    second = create_research_proposal("UK interest rate current", db_path=db_path)
    assert len(list_pending_research(db_path=db_path)) == 2

    cancelled = decide_research_proposal(
        first["id"],
        approve=False,
        db_path=db_path,
    )
    assert cancelled["status"] == "rejected"
    assert len(list_pending_research(db_path=db_path)) == 1

    # Cancelled and unknown IDs cannot be replayed or approved later.
    with pytest.raises(RuntimeError):
        decide_research_proposal(
            first["id"],
            approve=True,
            db_path=db_path,
            search_fn=lambda *_args: [],
        )
    with pytest.raises(FileNotFoundError):
        decide_research_proposal(
            "does-not-exist",
            approve=True,
            db_path=db_path,
            search_fn=lambda *_args: [],
        )

    outcome = decide_research_proposal(
        second["id"],
        approve=True,
        db_path=db_path,
        search_fn=lambda query, _max: [
            {"title": query, "url": "https://example.test", "snippet": "ok"}
        ],
    )
    assert outcome["status"] == "executed"
    assert list_pending_research(db_path=db_path) == []


def test_research_search_failure_is_clear_and_keeps_request_pending(tmp_path: Path) -> None:
    from backend.research import ResearchSearchError

    db_path = tmp_path / "research.db"
    proposal = create_research_proposal("UK interest rate current", db_path=db_path)

    def failing_search(_query: str, _max_results: int) -> list[dict]:
        raise ConnectionError("DuckDuckGo unreachable")

    with pytest.raises(ResearchSearchError, match="Public search failed.*DuckDuckGo"):
        decide_research_proposal(
            proposal["id"],
            approve=True,
            db_path=db_path,
            search_fn=failing_search,
        )

    # The approval stays pending so the user can retry or cancel.
    pending = list_pending_research(db_path=db_path)
    assert [item["id"] for item in pending] == [proposal["id"]]
