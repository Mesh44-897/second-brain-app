import hashlib
import re
from pathlib import Path

from backend.db import DEFAULT_DB_PATH, get_connection, init_db
from backend.files import SUPPORTED_TEXT_EXTENSIONS
from backend.projects import DEFAULT_PROJECTS_ROOT, SecurityPathError, resolve_safe_path

FTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS indexed_files (
    project_id TEXT NOT NULL,
    project_rel_path TEXT NOT NULL,
    file_rel_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    chunk_count INTEGER NOT NULL,
    PRIMARY KEY (project_rel_path, file_rel_path)
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    project_id UNINDEXED,
    project_rel_path UNINDEXED,
    file_rel_path UNINDEXED,
    chunk_index UNINDEXED,
    content
);
"""

def init_fts(db_path: Path = DEFAULT_DB_PATH) -> None:
    """Create the file-tracking and FTS5 keyword search tables."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.executescript(FTS_SCHEMA_SQL)

def chunk_text(text: str, chunk_size: int = 500, overlap: int = 80) -> list[str]:
    """Split text into overlapping character chunks without losing boundary words."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    step = max(1, chunk_size - overlap)
    while start < len(cleaned):
        piece = cleaned[start : start + chunk_size].strip()
        if piece:
            chunks.append(piece)
        start += step
    return chunks

def sync_keyword_index(
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
    force_rebuild: bool = False,
) -> dict:
    """
    Synchronize all registered projects' text files into SQLite FTS5.
    Detects new, edited, and deleted/trashed files. Reports skipped attachments.
    """
    init_fts(db_path)

    with get_connection(db_path) as conn:
        if force_rebuild:
            conn.execute("DELETE FROM chunks_fts;")
            conn.execute("DELETE FROM indexed_files;")

        projects = conn.execute(
            "SELECT id, relative_path FROM projects"
        ).fetchall()

        existing_rows = conn.execute(
            "SELECT project_rel_path, file_rel_path, file_sha256 FROM indexed_files"
        ).fetchall()
        existing_map = {
            (r["project_rel_path"], r["file_rel_path"]): r["file_sha256"]
            for r in existing_rows
        }

        seen_keys: set[tuple[str, str]] = set()
        indexed_count = 0
        unchanged_count = 0
        skipped_unsupported: list[str] = []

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
                file_rel = entry.relative_to(proj_dir).as_posix()
                if entry.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
                    skipped_unsupported.append(f"{proj_rel}/{file_rel}")
                    continue

                key = (proj_rel, file_rel)
                seen_keys.add(key)

                content = entry.read_text(encoding="utf-8")
                file_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

                if existing_map.get(key) == file_hash:
                    unchanged_count += 1
                    continue

                # Remove stale chunks for this file before inserting updated chunks
                conn.execute(
                    """
                    DELETE FROM chunks_fts
                    WHERE project_rel_path = ? AND file_rel_path = ?
                    """,
                    (proj_rel, file_rel),
                )
                chunks = chunk_text(content)
                for idx, chunk in enumerate(chunks):
                    conn.execute(
                        """
                        INSERT INTO chunks_fts (
                            project_id, project_rel_path, file_rel_path, chunk_index, content
                        )
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (proj_id, proj_rel, file_rel, idx, chunk),
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO indexed_files (
                        project_id, project_rel_path, file_rel_path, file_sha256, chunk_count
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (proj_id, proj_rel, file_rel, file_hash, len(chunks)),
                )
                indexed_count += 1

        # Remove any files that were trashed or deleted since last sync
        removed_count = 0
        for old_key in set(existing_map.keys()) - seen_keys:
            conn.execute(
                """
                DELETE FROM chunks_fts
                WHERE project_rel_path = ? AND file_rel_path = ?
                """,
                old_key,
            )
            conn.execute(
                """
                DELETE FROM indexed_files
                WHERE project_rel_path = ? AND file_rel_path = ?
                """,
                old_key,
            )
            removed_count += 1

    return {
        "indexed_files": indexed_count,
        "unchanged_files": unchanged_count,
        "removed_files": removed_count,
        "skipped_unsupported": skipped_unsupported,
    }
def _build_safe_fts_query(user_query: str) -> str:
    """Extract alphanumeric words and join with OR so punctuation never breaks FTS5 syntax."""
    tokens = re.findall(r"[a-zA-Z0-9_]+", user_query.lower())
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in tokens)

def search_keyword_chunks(
    query: str,
    limit: int = 5,
    excluded_project_ids: list[str] | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    """Search indexed project chunks using SQLite FTS5 BM25 ranking."""
    init_fts(db_path)
    fts_query = _build_safe_fts_query(query)
    if not fts_query:
        return []

    excluded = set(excluded_project_ids or [])

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT project_id, project_rel_path, file_rel_path, chunk_index, content,
                   bm25(chunks_fts) AS rank
            FROM chunks_fts
            WHERE chunks_fts MATCH ?
            ORDER BY rank ASC
            LIMIT ?
            """,
            (fts_query, limit * 3),
        ).fetchall()

    results: list[dict] = []
    for row in rows:
        if row["project_id"] in excluded:
            continue
        results.append(
            {
                "project_id": row["project_id"],
                "project_rel_path": row["project_rel_path"],
                "file_rel_path": row["file_rel_path"],
                "chunk_index": int(row["chunk_index"]),
                "content": row["content"],
                "score": float(-row["rank"]),  # BM25 in SQLite is negative; flip so higher = better
            }
        )
        if len(results) >= limit:
            break

    return results

# Filter Stop Words
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "between", "by", "can", "current",
    "do", "does", "for", "from", "have", "how", "i", "in", "is", "it", "me", "my",
    "of", "on", "or", "please", "should", "tell", "that", "the", "this", "to",
    "what", "when", "where", "which", "who", "why", "with", "would", "you", "your",
}

def _build_safe_fts_query(user_query: str) -> str:
    """Extract meaningful alphanumeric keywords and join with OR."""
    tokens = [
        tok
        for tok in re.findall(r"[a-zA-Z0-9_]+", user_query.lower())
        if tok not in STOP_WORDS and len(tok) > 1
    ]
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in tokens)
