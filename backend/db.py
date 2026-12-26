import sqlite3
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = APP_ROOT / "second-brain-data" / "second_brain.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    display_name TEXT NOT NULL,
    start_year INTEGER NOT NULL,
    relative_path TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    is_private INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    project_id TEXT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    model TEXT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    used_notes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS approval_requests (
    id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL,
    target_path TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'executed', 'failed')),
    created_at TEXT NOT NULL,
    decided_at TEXT NULL,
    executed_at TEXT NULL
);
"""


def get_connection(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with WAL mode and foreign keys enabled."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    """Create core tables and apply additive migrations for existing databases."""
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "attachments_json" not in columns:
            conn.execute(
                "ALTER TABLE messages "
                "ADD COLUMN attachments_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "used_notes" not in columns:
            conn.execute(
                "ALTER TABLE messages "
                "ADD COLUMN used_notes INTEGER NOT NULL DEFAULT 0"
            )
        approval_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'approval_requests'"
        ).fetchone()
        if approval_sql and "'failed'" not in str(approval_sql["sql"] or ""):
            # Rebuild older approval tables whose CHECK constraint predates
            # terminal 'failed' note-verification outcomes.
            conn.executescript(
                """
                ALTER TABLE approval_requests RENAME TO approval_requests_old;
                CREATE TABLE approval_requests (
                    id TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    target_path TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'executed', 'failed')),
                    created_at TEXT NOT NULL,
                    decided_at TEXT NULL,
                    executed_at TEXT NULL
                );
                INSERT INTO approval_requests
                    (id, action_type, target_path, payload_sha256, status, created_at, decided_at, executed_at)
                SELECT id, action_type, target_path, payload_sha256, status, created_at, decided_at, executed_at
                FROM approval_requests_old;
                DROP TABLE approval_requests_old;
                """
            )
