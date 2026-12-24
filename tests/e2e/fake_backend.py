"""Uvicorn entrypoint for E2E tests with deterministic public search.

The real app calls DuckDuckGo when a public research request is approved.
E2E tests must stay offline and deterministic, so this wrapper injects a
fake search function into the imported FastAPI module before serving it.
"""

import argparse
import io
import sys
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn

import backend.main as main
from backend import attachments, research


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


def _fake_import_image_from_url(
    project_rel_path: str,
    url: str,
    *,
    caption: str | None = None,
    projects_root=None,
) -> dict:
    """Handle a synthetic public URL offline; delegate everything else."""
    if url.strip().startswith("https://example.test/"):
        buffer = io.BytesIO()
        Image.new("RGB", (96, 64), (42, 116, 173)).save(buffer, format="PNG")
        filename = Path(urlparse(url).path).name or "gate-design.png"
        return attachments.save_image_bytes(
            project_rel_path,
            buffer.getvalue(),
            original_filename=filename,
            source_url=url.strip(),
            caption=caption,
            projects_root=projects_root or main.DEFAULT_PROJECTS_ROOT,
        )
    return attachments.import_image_from_url(
        project_rel_path,
        url,
        caption=caption,
        projects_root=projects_root or main.DEFAULT_PROJECTS_ROOT,
    )


main.import_image_from_url = _fake_import_image_from_url


def main_entry() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    uvicorn.run(main.app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main_entry()
