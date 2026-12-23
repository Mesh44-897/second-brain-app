from pathlib import Path

from backend.db import DEFAULT_DB_PATH
from backend.keyword_index import search_keyword_chunks, sync_keyword_index
from backend.projects import DEFAULT_PROJECTS_ROOT, SecurityPathError, resolve_safe_path
from backend.vector_index import (
    DEFAULT_QDRANT_PATH,
    EmbedFn,
    embed_texts_ollama,
    search_vector_chunks,
    sync_vector_index,
)

def sync_all_indexes(
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
    force_rebuild: bool = False,
) -> dict:
    """Synchronize both SQLite FTS5 and Qdrant vector indexes from authoritative files."""
    kw_stats = sync_keyword_index(
        projects_root=projects_root,
        db_path=db_path,
        force_rebuild=force_rebuild,
    )
    vec_stats = sync_vector_index(
        projects_root=projects_root,
        db_path=db_path,
        qdrant_path=qdrant_path,
        embed_fn=embed_fn,
        force_rebuild=force_rebuild,
    )
    return {
        "keyword": kw_stats,
        "vector": vec_stats,
    }

def hybrid_retrieve(
    query: str,
    limit: int = 5,
    max_context_chars: int = 6000,
    excluded_project_ids: list[str] | None = None,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
) -> list[dict]:
    """
    Combine SQLite FTS5 keyword hits and Qdrant semantic hits via Reciprocal Rank Fusion,
    then verify each hit against the current file on disk.
    """
    kw_hits = search_keyword_chunks(
        query,
        limit=limit * 2,
        excluded_project_ids=excluded_project_ids,
        db_path=db_path,
    )
    vec_hits = search_vector_chunks(
        query,
        limit=limit * 2,
        excluded_project_ids=excluded_project_ids,
        qdrant_path=qdrant_path,
        embed_fn=embed_fn,
    )

    fused: dict[tuple[str, str, int], dict] = {}
    rrf_k = 60.0

    for rank, item in enumerate(kw_hits, start=1):
        key = (item["project_rel_path"], item["file_rel_path"], item["chunk_index"])
        entry = fused.setdefault(
            key,
            {
                **item,
                "rrf_score": 0.0,
                "matched_by": [],
            },
        )
        entry["rrf_score"] += 1.0 / (rrf_k + rank)
        entry["matched_by"].append("keyword")

    for rank, item in enumerate(vec_hits, start=1):
        key = (item["project_rel_path"], item["file_rel_path"], item["chunk_index"])
        entry = fused.setdefault(
            key,
            {
                **item,
                "rrf_score": 0.0,
                "matched_by": [],
            },
        )
        entry["rrf_score"] += 1.0 / (rrf_k + rank)
        entry["matched_by"].append("semantic")

    ranked = sorted(fused.values(), key=lambda x: x["rrf_score"], reverse=True)

    verified_results: list[dict] = []
    total_chars = 0

    for item in ranked:
        try:
            disk_path = resolve_safe_path(
                f"{item['project_rel_path']}/{item['file_rel_path']}",
                root=projects_root,
            )
        except SecurityPathError:
            continue

        if not disk_path.is_file():
            # File was trashed or deleted since last index sync
            continue

        # For measurement/cut-list files, load the full file so calculations are never truncated
        if disk_path.name == "measurements.md":
            verified_text = disk_path.read_text(encoding="utf-8").strip()
        else:
            verified_text = item["content"]

        if total_chars + len(verified_text) > max_context_chars and verified_results:
            break

        verified_results.append(
            {
                "project_id": item["project_id"],
                "project_rel_path": item["project_rel_path"],
                "file_rel_path": item["file_rel_path"],
                "chunk_index": item["chunk_index"],
                "content": verified_text,
                "rrf_score": round(item["rrf_score"], 5),
                "matched_by": item["matched_by"],
            }
        )
        total_chars += len(verified_text)
        if len(verified_results) >= limit:
            break

    return verified_results
