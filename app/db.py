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
    source TEXT NOT NULL DEFAULT 'manual',   -- manual | rule | ai | default
    confidence REAL,
    updated_at TEXT NOT NULL,
    rule_id TEXT,                            -- id(s) of the rule(s) that produced a source='rule' value
    locked INTEGER NOT NULL DEFAULT 0,       -- 1 = user decision: normal runs never change this cell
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
-- Change history (see docs/HISTORY.md). One batch per user action / job / migration.
CREATE TABLE IF NOT EXISTS change_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,     -- manual|ai_job|rules|schema_apply|reimport|restore|delete|import|unlock|lock
    title TEXT NOT NULL,
    job_id TEXT,
    count INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_change_batches_job ON change_batches(job_id);
CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES change_batches(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,      -- tag | bookmark | schema
    bookmark_id INTEGER,     -- no FK: deleted bookmarks keep their history
    dim_key TEXT,
    old_value TEXT, old_source TEXT, old_locked INTEGER, old_rule_id TEXT, old_confidence REAL,
    new_value TEXT, new_source TEXT, new_locked INTEGER, new_rule_id TEXT, new_confidence REAL,
    reverted_by INTEGER      -- change_batches.id of the restore that undid this entry
);
CREATE INDEX IF NOT EXISTS idx_change_log_batch ON change_log(batch_id);
CREATE INDEX IF NOT EXISTS idx_change_log_cell ON change_log(bookmark_id, dim_key);
"""

# Columns added after the first release (ALTER TABLE on old databases).
_JOB_COLUMNS = {
    "source": "TEXT",     # LLM source name the job used (last one, after a fallback)
    "failure": "TEXT",    # JSON {kind_hint, code, message, source, ...} when the job stopped on an LLM error
    "note": "TEXT",       # live status line ("等待額度 30 秒", "正在用更大的上限重試（第 2 次）")
}


_TAG_COLUMNS = {
    "rule_id": "TEXT",
    "locked": "INTEGER NOT NULL DEFAULT 0",
}


class Connection(sqlite3.Connection):
    """sqlite3 connection that can carry the active change-history batch
    (``history_batch``, see services/history.py)."""
    history_batch = None


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: str) -> sqlite3.Connection:
    """Open a standalone connection (use in background threads)."""
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False, factory=Connection)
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
    have = {r["name"] for r in conn.execute("PRAGMA table_info(tags)")}
    for col, typ in _TAG_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE tags ADD COLUMN {col} {typ}")
            if col == "locked":
                # manual edits are user decisions: they become locked cells
                conn.execute("UPDATE tags SET locked=1 WHERE source='manual'")
    conn.commit()
    conn.close()


def init_app(app):
    init_db(app.config["DATABASE"])
    app.teardown_appcontext(close_db)
