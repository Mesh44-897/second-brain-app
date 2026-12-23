"""Uvicorn entrypoint for E2E tests with deterministic public search.

The real app calls DuckDuckGo when a public research request is approved.
E2E tests must stay offline and deterministic, so this wrapper injects a
fake search function into the imported FastAPI module before serving it.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn

import backend.main as main
from backend import research


def fake_public_search(query: str, max_results: int = 5) -> list[dict]:
    if "TRIGGER_SEARCH_FAIL" in query:
        raise ConnectionError("simulated DuckDuckGo outage")
    return [
        {
            "title": f"Example result for {query}",
            "url": "https://example.test/public-result-1",
            "snippet": "Deterministic public search result snippet.",
        },
        {
            "title": "Second public result",
            "url": "https://example.test/public-result-2",
            "snippet": "Another deterministic snippet for browser tests.",
        },
    ][:max_results]


def _decide_research_with_fake_search(
    approval_id: str,
    approve: bool,
    db_path,
    **_kwargs,
) -> dict:
    return research.decide_research_proposal(
        approval_id,
        approve=approve,
        db_path=db_path,
        search_fn=fake_public_search,
    )


main.decide_research_proposal = _decide_research_with_fake_search


def main_entry() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    uvicorn.run(main.app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main_entry()
