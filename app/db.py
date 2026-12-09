import sqlite3
from datetime import datetime, timezone

from flask import current_app, g

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bookmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    title TEXT,
    folder TEXT,
    account TEXT,
    added_at TEXT,
    modified_at TEXT,
    page_summary TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(url, account)
);
CREATE TABLE IF NOT EXISTS tags (
    bookmark_id INTEGER NOT NULL REFERENCES bookmarks(id) ON DELETE CASCADE,
    dim_key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    confidence REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bookmark_id, dim_key)
);
CREATE INDEX IF NOT EXISTS idx_tags_dim ON tags(dim_key, value);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    params TEXT,
    status TEXT NOT NULL,
    total INTEGER DEFAULT 0,
    done INTEGER DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
-- One row per LLM chat attempt (INTEGRATION_GUIDE 2.8). NO prompt/reply content, NO keys.
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    source TEXT NOT NULL,
    seconds REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    finish_reason TEXT,
    kind_hint TEXT,
    code TEXT,
    ok INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_source ON llm_calls(source, id);
"""

# Columns added after the first release (ALTER TABLE on old databases).
_JOB_COLUMNS = {
    "source": "TEXT",     # LLM source name the job used (last one, after a fallback)
    "failure": "TEXT",    # JSON {kind_hint, code, message, source, ...} when the job stopped on an LLM error
    "note": "TEXT",       # live status line ("等待額度 30 秒", "正在用更大的上限重試（第 2 次）")
}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: str) -> sqlite3.Connection:
    """Open a standalone connection (use in background threads)."""
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db() -> sqlite3.Connection:
    """Request-scoped connection."""
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(path: str):
    conn = connect(path)
    conn.executescript(SCHEMA_SQL)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    for col, typ in _JOB_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
    conn.commit()
    conn.close()


def init_app(app):
    init_db(app.config["DATABASE"])
    app.teardown_appcontext(close_db)
