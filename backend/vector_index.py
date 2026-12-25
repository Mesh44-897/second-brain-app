from collections.abc import Callable
import hashlib
from pathlib import Path
import uuid
import httpx2
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from backend.config import get_embed_model, get_ollama_base_url
from backend.db import APP_ROOT, DEFAULT_DB_PATH, get_connection, init_db
from backend.files import SUPPORTED_TEXT_EXTENSIONS
from backend.keyword_index import chunk_text
from backend.projects import DEFAULT_PROJECTS_ROOT, SecurityPathError, resolve_safe_path

DEFAULT_QDRANT_PATH = APP_ROOT / "second-brain-data" / "qdrant_storage"
COLLECTION_NAME = "second_brain_chunks"

EmbedFn = Callable[[list[str]], list[list[float]]]

OLLAMA_EMBED_BATCH_SIZE = 64


def embed_texts_ollama(
    texts: list[str],
    model: str | None = None,
) -> list[list[float]]:
    """Generate local embeddings via Ollama's /api/embed endpoint.

    Ollama rejects very large single embed requests (HTTP 400 from its
    tokenizer), so send bounded batches and concatenate the results in order.
    """
    if not texts:
        return []
    model = model or get_embed_model()
    embeddings: list[list[float]] = []
    with httpx2.Client(timeout=60.0, trust_env=False) as client:
        for start in range(0, len(texts), OLLAMA_EMBED_BATCH_SIZE):
            batch = texts[start : start + OLLAMA_EMBED_BATCH_SIZE]
            response = client.post(
                f"{get_ollama_base_url()}/api/embed",
                json={"model": model, "input": batch},
            )
            response.raise_for_status()
            data = response.json()
            batch_embeddings = data["embeddings"]
            if len(batch_embeddings) != len(batch):
                raise RuntimeError(
                    "Ollama embed returned an unexpected number of vectors."
                )
            embeddings.extend(batch_embeddings)
    return embeddings

def _point_id(project_rel_path: str, file_rel_path: str, chunk_index: int) -> str:
    key = f"{project_rel_path}:{file_rel_path}:{chunk_index}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))

def _ensure_collection(client: QdrantClient, vector_size: int) -> None:
    existing = {c.name for c in client.get_collections().collections}
    if COLLECTION_NAME not in existing:
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
        )

def sync_vector_index(
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
    force_rebuild: bool = False,
) -> dict:
    """Sync active project text chunks into local Qdrant storage."""
    init_db(db_path)
    qdrant_path.mkdir(parents=True, exist_ok=True)

    with get_connection(db_path) as conn:
        projects = conn.execute("SELECT id, relative_path FROM projects").fetchall()

    desired_points: list[tuple[str, dict]] = []
    for proj in projects:
        proj_id = proj["id"]
        proj_rel = proj["relative_path"]
        try:
            proj_dir = resolve_safe_path(proj_rel, root=projects_root)
        except SecurityPathError:
            continue
        if not proj_dir.is_dir():
            continue

        for entry in sorted(proj_dir.rglob("*")):
            if entry.is_symlink() or not entry.is_file() or entry.name.startswith("."):
                continue
            if entry.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
                continue

            file_rel = entry.relative_to(proj_dir).as_posix()
            content = entry.read_text(encoding="utf-8")
            file_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

            for idx, chunk in enumerate(chunk_text(content)):
                pid = _point_id(proj_rel, file_rel, idx)
                payload = {
                    "project_id": proj_id,
                    "project_rel_path": proj_rel,
                    "file_rel_path": file_rel,
                    "chunk_index": idx,
                    "file_sha256": file_hash,
                    "content": chunk,
                }
                desired_points.append((pid, payload))

    client = QdrantClient(path=str(qdrant_path))
    try:
        collection_exists = COLLECTION_NAME in {
            c.name for c in client.get_collections().collections
        }
        if force_rebuild and collection_exists:
            client.delete_collection(COLLECTION_NAME)
            collection_exists = False

        if not desired_points:
            # Remove orphaned vectors when the last project/file disappears.
            if collection_exists:
                client.delete_collection(COLLECTION_NAME)
            return {"indexed_chunks": 0}

        texts = [item[1]["content"] for item in desired_points]
        vectors = embed_fn(texts)
        _ensure_collection(client, vector_size=len(vectors[0]))

        # Remove stale points that no longer exist on disk (e.g., trashed files)
        desired_ids = {item[0] for item in desired_points}
        existing_records, _ = client.scroll(
            collection_name=COLLECTION_NAME,
            limit=10_000,
            with_payload=False,
            with_vectors=False,
        )
        stale_ids = [str(rec.id) for rec in existing_records if str(rec.id) not in desired_ids]
        if stale_ids:
            client.delete(collection_name=COLLECTION_NAME, points_selector=stale_ids)

        points = [
            PointStruct(id=pid, vector=vec, payload=payload)
            for (pid, payload), vec in zip(desired_points, vectors, strict=True)
        ]
        client.upsert(collection_name=COLLECTION_NAME, points=points)
        return {"indexed_chunks": len(points)}
    finally:
        client.close()

def delete_project_vectors(
    project_id: str | None = None,
    project_rel_path: str | None = None,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
) -> dict:
    """Remove stored Qdrant points for a project without calling Ollama."""
    if not project_id and not project_rel_path:
        raise ValueError("project_id or project_rel_path is required.")
    if not qdrant_path.is_dir():
        return {"deleted_points": 0}

    client = QdrantClient(path=str(qdrant_path))
    try:
        if COLLECTION_NAME not in {
            c.name for c in client.get_collections().collections
        }:
            return {"deleted_points": 0}

        matching_ids: list[str] = []
        offset = None
        while True:
            records, next_offset = client.scroll(
                collection_name=COLLECTION_NAME,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for record in records:
                payload = record.payload or {}
                if (project_id and payload.get("project_id") == project_id) or (
                    project_rel_path
                    and payload.get("project_rel_path") == project_rel_path
                ):
                    matching_ids.append(str(record.id))
            if next_offset is None:
                break
            offset = next_offset

        if matching_ids:
            client.delete(
                collection_name=COLLECTION_NAME,
                points_selector=matching_ids,
            )
        return {"deleted_points": len(matching_ids)}
    finally:
        client.close()


def search_vector_chunks(
    query: str,
    limit: int = 5,
    excluded_project_ids: list[str] | None = None,
    qdrant_path: Path = DEFAULT_QDRANT_PATH,
    embed_fn: EmbedFn = embed_texts_ollama,
) -> list[dict]:
    """Search Qdrant local storage by semantic vector similarity."""
    cleaned = query.strip()
    if not cleaned or not qdrant_path.is_dir():
        return []

    excluded = set(excluded_project_ids or [])
    client = QdrantClient(path=str(qdrant_path))
    try:
        if COLLECTION_NAME not in {c.name for c in client.get_collections().collections}:
            return []

        query_vec = embed_fn([cleaned])[0]
        response = client.query_points(
            collection_name=COLLECTION_NAME,
            query=query_vec,
            limit=limit * 3,
            with_payload=True,
        )

        results: list[dict] = []
        for hit in response.points:
            payload = hit.payload or {}
            if payload.get("project_id") in excluded:
                continue
            results.append(
                {
                    "project_id": payload["project_id"],
                    "project_rel_path": payload["project_rel_path"],
                    "file_rel_path": payload["file_rel_path"],
                    "chunk_index": int(payload["chunk_index"]),
                    "content": payload["content"],
                    "score": float(hit.score),
                }
            )
            if len(results) >= limit:
                break
        return results
    finally:
        client.close()
